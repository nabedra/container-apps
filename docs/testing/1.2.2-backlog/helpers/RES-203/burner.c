/* RES-203 test program (static, in a busybox image). It runs as PID 1 of a pod container and is driven by signals
 * that the check sends with `docker kill -s`:
 *
 *   burner mem  TARGET_MIB RAMP_S SEED   idle; SIGUSR1: grows to TARGET_MIB over RAMP_S s, in steps of 1 MiB, at a rate that is
 *                                        proportional to the target (so a bigger target is always the bigger process during
 *                                        the ramp); SIGUSR2: gives everything back (munmap) and is idle again.
 *   burner hold MIB SEED                 takes MIB at once and keeps it.
 *   burner cpu  THREADS                  idle; SIGUSR1: THREADS threads spin (count); SIGUSR2: they stop.
 *   burner sample MIB SEED               writes MIB of the memory generator's bytes to stdout (compressibility test, run on the host).
 *
 * Memory is made of real, incompressible pages: every 8 bytes of every page is the next output of xorshift64* (seeded with SEED),
 * written by the program itself, so the kernel cannot share, merge or zero-page it and a compressing swap would gain nothing.
 * Every line it prints starts with CLOCK_REALTIME seconds and ends with its resident size from /proc/self/statm.
 * SIGTERM ends it at once.
 * Build: gcc -static -O2 -pthread -o burner burner.c
 */
#define _GNU_SOURCE
#include <errno.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#define MIB (1UL << 20)
#define MAXCHUNKS 1024

static volatile sig_atomic_t want_go, want_release;
static volatile int spin;
static uint64_t rng_state;
static void *chunks[MAXCHUNKS];
static int nchunks;

static double now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static double mono(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static double rss_mib(void) {
    FILE *f = fopen("/proc/self/statm", "r");
    long a = 0, b = 0;
    if (f) {
        if (fscanf(f, "%ld %ld", &a, &b) != 2) b = 0;
        fclose(f);
    }
    return b * (double)sysconf(_SC_PAGESIZE) / MIB;
}

static uint64_t next64(void) {
    uint64_t x = rng_state;
    x ^= x >> 12;
    x ^= x << 25;
    x ^= x >> 27;
    rng_state = x;
    return x * 2685821657736338717ULL;
}

static void seed(uint64_t s) { rng_state = s ? s * 0x9E3779B97F4A7C15ULL + 1 : 88172645463325252ULL; }

static void log_line(const char *what, long held) {
    printf("%.3f %s held=%ldMiB rss=%.1fMiB\n", now(), what, held, rss_mib());
    fflush(stdout);
}

static int grow_one(void) {
    if (nchunks >= MAXCHUNKS) return -1;
    void *p = mmap(0, MIB, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) return -1;
    uint64_t *w = p;
    for (size_t i = 0; i < MIB / 8; i++) w[i] = next64();
    chunks[nchunks++] = p;
    return 0;
}

static void release_all(void) {
    while (nchunks > 0) munmap(chunks[--nchunks], MIB);
}

static void on_usr1(int s) { (void)s; want_go = 1; }
static void on_usr2(int s) { (void)s; want_release = 1; }
static void on_term(int s) { (void)s; _exit(0); }

static void install(void) {
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sigaction(SIGUSR1, &sa, 0);
    sa.sa_handler = on_usr2;
    sigaction(SIGUSR2, &sa, 0);
    sa.sa_handler = on_term;
    sigaction(SIGTERM, &sa, 0);
    sigaction(SIGINT, &sa, 0);
}

static void nap_ms(long ms) {
    struct timespec ts = {ms / 1000, (ms % 1000) * 1000000L};
    nanosleep(&ts, 0);
}

static void *spinner(void *arg) {
    (void)arg;
    volatile unsigned long long n = 0;
    for (;;) {
        if (spin) n++;
        else nap_ms(20);
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 2) return 2;
    install();
    if (!strcmp(argv[1], "sample") && argc == 4) {
        long mb = atol(argv[2]);
        seed(strtoull(argv[3], 0, 10));
        static uint64_t buf[MIB / 8];
        for (long i = 0; i < mb; i++) {
            for (size_t j = 0; j < MIB / 8; j++) buf[j] = next64();
            fwrite(buf, 1, MIB, stdout);
        }
        return 0;
    }
    if (!strcmp(argv[1], "hold") && argc == 4) {
        long mb = atol(argv[2]);
        seed(strtoull(argv[3], 0, 10));
        printf("%.3f hold pid=%d target=%ldMiB\n", now(), (int)getpid(), mb);
        for (long i = 0; i < mb; i++)
            if (grow_one()) return 3;
        log_line("holding", nchunks);
        for (;;) pause();
    }
    if (!strcmp(argv[1], "mem") && argc == 5) {
        long target = atol(argv[2]);
        double ramp = atof(argv[3]);
        seed(strtoull(argv[4], 0, 10));
        printf("%.3f idle pid=%d target=%ldMiB ramp=%.1fs\n", now(), (int)getpid(), target, ramp);
        fflush(stdout);
        for (;;) {
            if (want_release) {
                want_release = 0;
                release_all();
                log_line("released", nchunks);
            }
            if (want_go) {
                want_go = 0;
                double t0 = mono();
                log_line("ramp-start", nchunks);
                while (nchunks < target) {
                    double want = target * ((mono() - t0) / ramp);
                    if (want > target) want = target;
                    while (nchunks < (long)want && nchunks < target)
                        if (grow_one()) return 3;
                    if (want_release) break;
                    nap_ms(20);
                }
                log_line(nchunks >= target ? "ramp-done" : "ramp-cut", nchunks);
            }
            nap_ms(20);
        }
    }
    if (!strcmp(argv[1], "cpu") && argc == 3) {
        int n = atoi(argv[2]);
        if (n < 1 || n > 64) return 2;
        for (int i = 0; i < n; i++) {
            pthread_t t;
            if (pthread_create(&t, 0, spinner, 0)) return 3;
        }
        printf("%.3f cpu-idle pid=%d threads=%d\n", now(), (int)getpid(), n);
        fflush(stdout);
        for (;;) {
            if (want_release) {
                want_release = 0;
                spin = 0;
                printf("%.3f cpu-stop\n", now());
                fflush(stdout);
            }
            if (want_go) {
                want_go = 0;
                spin = 1;
                printf("%.3f cpu-spin\n", now());
                fflush(stdout);
            }
            nap_ms(10);
        }
    }
    return 2;
}
