/* RES-013 busy program. `spin [threads [seconds]]`: starts `threads` (default 4) threads that do nothing but
 * count, forever or for `seconds`. Each thread prints its kernel thread id when it starts, so the log shows
 * how many threads ran. SIGTERM ends the process at once (it may be PID 1 of a container).
 * Build: gcc -static -O2 -pthread -o spin spin.c
 */
#define _GNU_SOURCE
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <unistd.h>

static volatile unsigned long long counter[64][8];

static void *busy(void *arg) {
    long i = (long)arg;
    printf("thread %ld tid=%ld started\n", i, (long)syscall(SYS_gettid));
    fflush(stdout);
    for (;;) counter[i][0]++;
    return 0;
}

static void on_term(int sig) {
    (void)sig;
    _exit(0);
}

int main(int argc, char **argv) {
    int n = argc > 1 ? atoi(argv[1]) : 4;
    int secs = argc > 2 ? atoi(argv[2]) : 0;
    if (n < 1 || n > 64) return 2;
    signal(SIGTERM, on_term);
    signal(SIGINT, on_term);
    printf("spin pid=%d threads=%d seconds=%d\n", (int)getpid(), n, secs);
    fflush(stdout);
    for (long i = 0; i < n; i++) {
        pthread_t t;
        if (pthread_create(&t, 0, busy, (void *)i)) return 3;
    }
    if (secs > 0) {
        sleep((unsigned)secs);
        printf("spin done\n");
        fflush(stdout);
        return 0;
    }
    for (;;) pause();
}
