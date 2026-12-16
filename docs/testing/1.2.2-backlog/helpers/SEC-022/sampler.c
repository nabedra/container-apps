// Process sampler for SEC-022. Reads /proc/<pid>/cmdline and /proc/<pid>/environ of every process
// in this PID namespace (run as root on the WSL host, that is every process of the host and of every
// machine container, inner Docker containers included) as fast as it can, on T threads staggered
// over one pass, and looks for the needles (the secret values) in them.
//
//   sampler NEEDLES STOPFILE OUTDIR THREADS [SCOPE...]
//
// NEEDLES: lines "label value". The values are never written out: a hit is logged with the label,
// the pid, the field and the first bytes of the field with the needle blanked. STOPFILE: the run
// ends when it exists. OUTDIR gets hits.log (one line per pid/field/label, first sighting, with the
// number of passes that saw it at the end), seen.log (every pid the first time and whenever its
// command line changed: pid, comm, cgroup, hash; the command line itself only for processes whose
// cgroup contains one of the SCOPE strings or whose comm is nca or echo), and passes-<k>.txt (the
// CLOCK_MONOTONIC start of every pass of thread k, in ns). The sampler never writes an environment.
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define CAP (1 << 20)
#define MAXPID (1 << 22)
#define MAXNEEDLE 128

typedef struct { char label[48]; char val[512]; size_t len; } Needle;
static Needle nd[MAXNEEDLE];
static int nn;
static const char *stopfile, *outdir;
static const char *scope[16];
static int nscope, nthreads;
static FILE *hitlog, *seenlog;
static pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
static volatile uint8_t *seen;      // pid seen
static volatile uint64_t *last;     // hash of the last command line per pid
static struct { int pid, field, needle; long passes; } hits[65536];
static int nhits;
static long truncated;

static uint64_t now_ns(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return t.tv_sec * 1000000000ull + t.tv_nsec; }

static ssize_t slurp(int dfd, const char *path, char *buf, size_t cap) {
    int fd = openat(dfd, path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    size_t n = 0;
    for (;;) {
        ssize_t r = read(fd, buf + n, cap - n);
        if (r <= 0) break;
        n += r;
        if (n == cap) { __sync_fetch_and_add(&truncated, 1); break; }
    }
    close(fd);
    return n;
}

static uint64_t fnv(const char *b, size_t n) { uint64_t h = 1469598103934665603ull; for (size_t i = 0; i < n; i++) { h ^= (unsigned char)b[i]; h *= 1099511628211ull; } return h; }

static void printable(FILE *f, const char *b, size_t n, size_t max) {
    // The field with NULs as spaces, every needle blanked as #.
    char tmp[600]; size_t m = n < max ? n : max;
    if (m > sizeof tmp - 1) m = sizeof tmp - 1;
    memcpy(tmp, b, m);
    for (int k = 0; k < nn; k++) {
        const char *p = b; size_t left = n;
        while ((p = memmem(p, left, nd[k].val, nd[k].len))) {
            size_t off = p - b;
            if (off < m) { size_t e = off + nd[k].len < m ? nd[k].len : m - off; memset(tmp + off, '#', e); }
            p += nd[k].len; left = n - (p - b);
        }
    }
    for (size_t i = 0; i < m; i++) { unsigned char c = tmp[i]; fputc(c == 0 ? ' ' : (isprint(c) ? c : '?'), f); }
}

static void note_hit(int pid, int field, int needle, const char *comm, const char *b, size_t n, uint64_t t) {
    pthread_mutex_lock(&mu);
    for (int i = 0; i < nhits; i++)
        if (hits[i].pid == pid && hits[i].field == field && hits[i].needle == needle) { hits[i].passes++; pthread_mutex_unlock(&mu); return; }
    if (nhits < 65536) { hits[nhits].pid = pid; hits[nhits].field = field; hits[nhits].needle = needle; hits[nhits].passes = 1; nhits++; }
    fprintf(hitlog, "HIT t=%llu pid=%d field=%s label=%s comm=%s text=\"", (unsigned long long)t, pid, field ? "environ" : "cmdline", nd[needle].label, comm);
    printable(hitlog, b, n, 200);
    fputs("\"\n", hitlog); fflush(hitlog);
    pthread_mutex_unlock(&mu);
}

static void get_comm(int dfd, int pid, char *comm) {
    char path[64];
    snprintf(path, sizeof path, "%d/comm", pid);
    ssize_t c = slurp(dfd, path, comm, 63);
    if (c < 0) c = 0;
    comm[c] = 0;
    if (c && comm[c - 1] == '\n') comm[c - 1] = 0;
}

static int probe[3];
static volatile uint64_t next_slot;
static uint64_t slot_ns;
#define PCAP (4u << 20)

static void slow_note(int dfd, int pid, const char *what, uint64_t ns) {
    char comm[64]; get_comm(dfd, pid, comm);
    pthread_mutex_lock(&mu);
    fprintf(hitlog, "SLOW pid=%d comm=%s read=%s ms=%.1f\n", pid, comm, what, ns / 1e6); fflush(hitlog);
    pthread_mutex_unlock(&mu);
}

#define MAXLIST 262144
static int by_pid_desc(const void *a, const void *b) { return *(const int *)b - *(const int *)a; }

typedef struct { int k; int *list; uint64_t *starts; size_t nstarts, capstarts; uint64_t procs; uint64_t env_reads; uint64_t *pt[3]; size_t npt[3]; } Th;

static void *run(void *arg) {
    Th *th = arg;
    char *cmd = malloc(CAP), *env = malloc(CAP), comm[64], cg[512], path[64];
    int procfd = open("/proc", O_RDONLY | O_DIRECTORY);
    for (;;) {
        if (access(stopfile, F_OK) == 0) break;
        if (slot_ns) {   // paced: every pass of every thread starts on a shared slot grid
            uint64_t slot = __sync_fetch_and_add(&next_slot, slot_ns), n0 = now_ns();
            if (n0 > slot + 4 * slot_ns) { next_slot = n0 + slot_ns; slot = n0; }   // fell behind: no catch-up burst
            while ((n0 = now_ns()) < slot) { if (slot - n0 > 300000) usleep(100); }
        }
        uint64_t t0 = now_ns();
        if (th->nstarts < th->capstarts) th->starts[th->nstarts++] = t0;
        // The directory is listed once, then walked from the highest pid down: a process that is
        // born after the previous pass started is the first one this pass reads. (Walking /proc in
        // its own order reads the newest processes last, a whole pass after they appeared.)
        DIR *d = fdopendir(dup(procfd));
        rewinddir(d);
        struct dirent *e;
        int nl = 0;
        while ((e = readdir(d)) && nl < MAXLIST) {
            if (e->d_name[0] < '1' || e->d_name[0] > '9') continue;
            int pid = atoi(e->d_name);
            if (pid > 0 && pid < MAXPID) th->list[nl++] = pid;
        }
        closedir(d);
        qsort(th->list, nl, sizeof(int), by_pid_desc);
        for (int li = 0; li < nl; li++) {
            int pid = th->list[li];
            snprintf(path, sizeof path, "%d/cmdline", pid);
            uint64_t r0 = now_ns();
            ssize_t n = slurp(procfd, path, cmd, CAP);
            if (now_ns() - r0 > 20000000) slow_note(procfd, pid, "cmdline", now_ns() - r0);
            if (n <= 0) continue;                 // kernel thread, zombie or already gone
            th->procs++;
            for (int j = 0; j < 3; j++)
                if (pid == probe[j] && th->npt[j] < PCAP) th->pt[j][th->npt[j]++] = now_ns();
            uint64_t h = fnv(cmd, n);
            int fresh = !seen[pid];
            int changed = last[pid] != h;
            for (int k = 0; k < nn; k++)
                if (memmem(cmd, n, nd[k].val, nd[k].len)) {
                    get_comm(procfd, pid, comm);
                    note_hit(pid, 0, k, comm, cmd, n, t0);
                }
            snprintf(path, sizeof path, "%d/environ", pid);
            r0 = now_ns();
            ssize_t m = slurp(procfd, path, env, CAP);
            if (now_ns() - r0 > 20000000) slow_note(procfd, pid, "environ", now_ns() - r0);
            th->env_reads++;
            for (int k = 0; k < nn && m > 0; k++)
                if (memmem(env, m, nd[k].val, nd[k].len)) {
                    get_comm(procfd, pid, comm);
                    note_hit(pid, 1, k, comm, env, m, t0);
                }
            if (fresh || changed) {
                seen[pid] = 1; last[pid] = h;
                get_comm(procfd, pid, comm);
                snprintf(path, sizeof path, "%d/cgroup", pid); ssize_t g = slurp(procfd, path, cg, sizeof cg - 1);
                if (g < 0) g = 0;
                cg[g] = 0;
                for (char *q = cg; *q; q++) if (*q == '\n') *q = ' ';
                int mine = !strncmp(comm, "nca", 3) || !strcmp(comm, "echo") || !strcmp(comm, "true");
                for (int s = 0; s < nscope; s++) if (strstr(cg, scope[s])) mine = 1;
                pthread_mutex_lock(&mu);
                fprintf(seenlog, "SEEN t=%llu pid=%d comm=%s cgroup=%.120s hash=%016llx%s", (unsigned long long)t0, pid, comm, cg, (unsigned long long)h, mine ? " cmd=\"" : "\n");
                if (mine) { printable(seenlog, cmd, n, 160); fputs("\"\n", seenlog); }
                pthread_mutex_unlock(&mu);
            }
        }
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc < 6) { fprintf(stderr, "usage: sampler NEEDLES STOPFILE OUTDIR THREADS SLOT_US [SCOPE...]\n"); return 2; }
    FILE *f = fopen(argv[1], "r");
    if (!f) { perror("needles"); return 2; }
    char line[1024];
    while (fgets(line, sizeof line, f) && nn < MAXNEEDLE) {
        char *sp = strchr(line, ' '); if (!sp) continue; *sp++ = 0;
        size_t l = strlen(sp); while (l && (sp[l - 1] == '\n' || sp[l - 1] == '\r')) sp[--l] = 0;
        if (!l) continue;
        snprintf(nd[nn].label, sizeof nd[nn].label, "%.47s", line); memcpy(nd[nn].val, sp, l); nd[nn].len = l; nn++;
    }
    fclose(f);
    stopfile = argv[2]; outdir = argv[3]; nthreads = atoi(argv[4]);
    slot_ns = (uint64_t)atoi(argv[5]) * 1000;
    for (int i = 6; i < argc && nscope < 16; i++) scope[nscope++] = argv[i];
    char p[512];
    snprintf(p, sizeof p, "%s/hits.log", outdir); hitlog = fopen(p, "w");
    snprintf(p, sizeof p, "%s/seen.log", outdir); seenlog = fopen(p, "w");
    seen = calloc(MAXPID, 1); last = calloc(MAXPID, 8);
    pthread_t tid[64]; Th th[64];
    // Probes: three long-lived processes at the 10, 50 and 90 percent mark of the pid order. Every read
    // of their command line is timestamped, so the gap between two reads of one process is measured.
    {
        int pids[8192], np = 0; DIR *d = opendir("/proc"); struct dirent *e; char path[64]; char one[64];
        while ((e = readdir(d)) && np < 8192) if (e->d_name[0] >= '1' && e->d_name[0] <= '9') {
            int pid = atoi(e->d_name); snprintf(path, sizeof path, "/proc/%d/cmdline", pid);
            int fd = open(path, O_RDONLY); if (fd < 0) continue; ssize_t r = read(fd, one, sizeof one); close(fd);
            if (r > 0) pids[np++] = pid;
        }
        closedir(d);
        for (int a = 0; a < np; a++) for (int b = a + 1; b < np; b++) if (pids[b] < pids[a]) { int t = pids[a]; pids[a] = pids[b]; pids[b] = t; }
        if (np >= 3) { probe[0] = pids[np / 10]; probe[1] = pids[np / 2]; probe[2] = pids[np * 9 / 10]; }
    }
    uint64_t t_start = now_ns();
    next_slot = t_start + 5000000;
    fprintf(hitlog, "START needles=%d threads=%d slot_us=%llu probes=%d,%d,%d\n", nn, nthreads, (unsigned long long)slot_ns / 1000, probe[0], probe[1], probe[2]); fflush(hitlog);
    for (int k = 0; k < nthreads; k++) {
        th[k] = (Th){ .k = k, .capstarts = 8u << 20 };
        th[k].list = malloc(MAXLIST * sizeof(int));
        th[k].starts = malloc(th[k].capstarts * 8);
        for (int j = 0; j < 3; j++) th[k].pt[j] = malloc(PCAP * 8);
        pthread_create(&tid[k], NULL, run, &th[k]);
        if (!slot_ns) usleep(1500);   // unpaced: stagger the threads
    }
    for (int k = 0; k < nthreads; k++) pthread_join(tid[k], NULL);
    uint64_t t_end = now_ns();
    uint64_t procs = 0, envr = 0;
    for (int k = 0; k < nthreads; k++) {
        snprintf(p, sizeof p, "%s/passes-%d.txt", outdir, k); FILE *o = fopen(p, "w");
        for (size_t i = 0; i < th[k].nstarts; i++) fprintf(o, "%llu\n", (unsigned long long)th[k].starts[i]);
        fclose(o); procs += th[k].procs; envr += th[k].env_reads;
        for (int j = 0; j < 3; j++) {
            snprintf(p, sizeof p, "%s/probe%d-%d.txt", outdir, j, k); o = fopen(p, "w");
            for (size_t i = 0; i < th[k].npt[j]; i++) fprintf(o, "%llu\n", (unsigned long long)th[k].pt[j][i]);
            fclose(o);
        }
    }
    for (int i = 0; i < nhits; i++) fprintf(hitlog, "COUNT pid=%d field=%s label=%s passes=%ld\n", hits[i].pid, hits[i].field ? "environ" : "cmdline", nd[hits[i].needle].label, hits[i].passes);
    fprintf(hitlog, "END duration_ns=%llu process_reads=%llu environ_reads=%llu truncated_reads=%ld\n", (unsigned long long)(t_end - t_start), (unsigned long long)procs, (unsigned long long)envr, truncated);
    fclose(hitlog); fclose(seenlog);
    return 0;
}
