/* RES-203 sampler. Runs inside a machine container (static binary): every INTERVAL_MS, on the monotonic clock, for
 * DURATION_MS, it reads a set of files and prints one line per file:
 *
 *   F <tick> <t_before> <t_after> <path> <content, newlines turned into '|'>
 *
 * t_before and t_after are CLOCK_REALTIME seconds read just before and just after the file was read; a file that cannot be
 * opened prints MISSING (a pod's cgroup is gone while its container is dead).
 * Usage: filesample INTERVAL_MS DURATION_MS FILE...
 * Build: gcc -static -O2 -o filesample filesample.c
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
    if (argc < 4) return 2;
    long interval = atol(argv[1]), duration = atol(argv[2]);
    long ticks = duration / interval + 1;
    struct timespec next;
    clock_gettime(CLOCK_MONOTONIC, &next);
    static char buf[16384];
    for (long tick = 0; tick < ticks; tick++) {
        for (int a = 3; a < argc; a++) {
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
            printf("F %ld %.6f %.6f %s %s\n", tick, t0, t1, argv[a], f ? buf : "MISSING");
        }
        fflush(stdout);
        if (tick + 1 == ticks) break;
        next.tv_nsec += interval * 1000000L;
        while (next.tv_nsec >= 1000000000L) {
            next.tv_nsec -= 1000000000L;
            next.tv_sec += 1;
        }
        clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &next, 0);
    }
    return 0;
}
