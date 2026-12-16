/* RES-013 sampler. Runs inside a machine container (static binary): once a second, on the second of the
 * monotonic clock, it reads a set of files and prints one line per file:
 *
 *   F <tick> <t_before> <t_after> <path> <content, newlines turned into '|'>
 *
 * t_before and t_after are CLOCK_REALTIME seconds read just before and just after the file was read.
 * Usage: cpusample SECONDS FILE...     (SECONDS ticks, the first at once; a missing file prints MISSING)
 * The caller names the cpu.stat files of the pod cgroups and of the machine's own cgroup, /proc/stat and /proc/loadavg.
 * Build: gcc -static -O2 -o cpusample cpusample.c
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static double real_now(void) {
    struct timespec ts;
    clock_gettime(CLOCK_REALTIME, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    int ticks = atoi(argv[1]);
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    static char buf[4096];
    for (int tick = 0; tick < ticks; tick++) {
        for (int a = 2; a < argc; a++) {
            double t0 = real_now();
            FILE *f = fopen(argv[a], "r");
            size_t k = 0;
            if (f) {
                k = fread(buf, 1, sizeof buf - 1, f);
                fclose(f);
            }
            double t1 = real_now();
            buf[k] = 0;
            for (size_t i = 0; i < k; i++)
                if (buf[i] == '\n') buf[i] = '|';
            printf("F %d %.6f %.6f %s %s\n", tick, t0, t1, argv[a], f ? buf : "MISSING");
        }
        fflush(stdout);
        if (tick + 1 == ticks) break;   /* no wait after the last reading: the caller stops the pods at once */
        next.tv_sec += 1;
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, 0);
    }
    return 0;
}
