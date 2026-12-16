/* RES-012 sampler. Runs inside a machine (static binary, no libraries): every 5 ms it looks for the
 * cgroups of Docker containers (system.slice/docker-<id>.scope and docker/<id>) whose first process is
 * named by argv[1] (default "python"), and prints one line per look at each of them:
 *
 *   S <epoch seconds> <scope> <pid> cur=<memory.current> peak=<memory.peak> max=<memory.max>
 *     swapmax=<memory.swap.max> swapcur=<memory.swap.current> events=<memory.events, ';'-joined>
 *   G <epoch seconds> <scope>        the cgroup is gone (the container's processes ended)
 *
 * The cgroup of a container goes away when its last process ends, so the last S line before G is what
 * can be read of it. Build: gcc -static -O2 -o sampler sampler.c
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#define MAXSEEN 64

static double now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static int slurp(const char *path, char *buf, size_t n) {
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    size_t k = fread(buf, 1, n - 1, f);
    fclose(f);
    buf[k] = 0;
    for (size_t i = 0; i < k; i++)
        if (buf[i] == '\n') buf[i] = (i + 1 == k) ? 0 : ';';
    return (int)k;
}

static int is_target(const char *dir, const char *comm, int *pid) {
    char path[512], buf[256], name[64];
    snprintf(path, sizeof path, "%s/cgroup.procs", dir);
    FILE *f = fopen(path, "r");
    if (!f) return 0;
    int p = 0, ok = 0;
    while (fscanf(f, "%d", &p) == 1) {
        snprintf(path, sizeof path, "/proc/%d/comm", p);
        if (slurp(path, name, sizeof name) > 0 && strncmp(name, comm, strlen(comm)) == 0) {
            *pid = p;
            ok = 1;
            break;
        }
    }
    fclose(f);
    (void)buf;
    return ok;
}

int main(int argc, char **argv) {
    const char *comm = argc > 1 ? argv[1] : "python";
    const char *roots[] = {"/sys/fs/cgroup/system.slice", "/sys/fs/cgroup/docker"};
    char seen[MAXSEEN][160];
    int nseen = 0;
    struct timespec nap = {0, 5 * 1000 * 1000};
    for (;;) {
        char live[MAXSEEN][160];
        int nlive = 0;
        for (int r = 0; r < 2; r++) {
            DIR *d = opendir(roots[r]);
            if (!d) continue;
            struct dirent *e;
            while ((e = readdir(d))) {
                if (strncmp(e->d_name, "docker-", 7) != 0 && r == 0) continue;
                if (r == 1 && strlen(e->d_name) != 64) continue;
                char dir[400];
                snprintf(dir, sizeof dir, "%s/%s", roots[r], e->d_name);
                int pid;
                if (!is_target(dir, comm, &pid)) continue;
                char path[480], cur[64], peak[64], max[64], smax[64], scur[64], ev[256];
                double t = now();
                const char *files[] = {"memory.current", "memory.peak", "memory.max", "memory.swap.max", "memory.swap.current", "memory.events"};
                char *outs[] = {cur, peak, max, smax, scur, ev};
                size_t sizes[] = {64, 64, 64, 64, 64, 256};
                for (int i = 0; i < 6; i++) {
                    snprintf(path, sizeof path, "%s/%s", dir, files[i]);
                    if (slurp(path, outs[i], sizes[i]) < 0) strcpy(outs[i], "?");
                }
                printf("S %.4f %s %d cur=%s peak=%s max=%s swapmax=%s swapcur=%s events=%s\n", t, e->d_name, pid, cur, peak, max, smax, scur, ev);
                if (nlive < MAXSEEN) snprintf(live[nlive++], 160, "%s", e->d_name);
                int known = 0;
                for (int i = 0; i < nseen; i++)
                    if (strcmp(seen[i], e->d_name) == 0) known = 1;
                if (!known && nseen < MAXSEEN) snprintf(seen[nseen++], 160, "%s", e->d_name);
            }
            closedir(d);
        }
        /* a scope seen before and not live now is gone; forget it so that a restart is reported again */
        for (int i = 0; i < nseen;) {
            int found = 0;
            for (int j = 0; j < nlive; j++)
                if (strcmp(seen[i], live[j]) == 0) found = 1;
            if (!found) {
                printf("G %.4f %s\n", now(), seen[i]);
                memmove(seen[i], seen[nseen - 1], 160);
                nseen--;
            } else
                i++;
        }
        fflush(stdout);
        nanosleep(&nap, NULL);
    }
}
