/* Test-only wall-clock step for one process (LD_PRELOAD), CLOCK_BOOTTIME and CLOCK_MONOTONIC untouched.
 *
 * From the older fixture's rollback_clock.c, with one change: the step does not exist from the start of the process.
 * The shim reads the file /run/sec047-step (a decimal number of seconds) at most every 100 ms of monotonic time and,
 * once the file exists, returns CLOCK_REALTIME (and the coarse variant) that many seconds earlier. The first reading
 * that finds a step writes one line to stderr, so the journal shows the moment the process saw it.
 *
 * Build: cc -shared -fPIC -O2 -Wall -Wextra -Werror -o clock_step.so clock_step.c -ldl
 * Inject only into one machine's nca.service with Environment=LD_PRELOAD=... ; never into a host or WSL.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static int (*next_clock_gettime)(clockid_t, struct timespec *);
static volatile long step_seconds = 0;
static volatile long long last_check_ns = 0;
static volatile int announced = 0;

static void resolve(void) {
    if (!next_clock_gettime) *(void **)(&next_clock_gettime) = dlsym(RTLD_NEXT, "clock_gettime");
}

static void refresh(void) {
    struct timespec now;
    if (next_clock_gettime(CLOCK_MONOTONIC, &now) != 0) return;
    long long ns = (long long)now.tv_sec * 1000000000LL + now.tv_nsec;
    if (ns - last_check_ns < 100000000LL) return;
    last_check_ns = ns;
    int fd = open("/run/sec047-step", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return;
    char buf[32];
    ssize_t n = read(fd, buf, sizeof(buf) - 1);
    close(fd);
    if (n <= 0) return;
    buf[n] = 0;
    long value = strtol(buf, NULL, 10);
    if (value > 0 && value != step_seconds) {
        step_seconds = value;
        if (!announced) {
            announced = 1;
            char msg[96];
            int len = snprintf(msg, sizeof(msg), "SEC047 fixture: process realtime stepped back %ld seconds\n", value);
            if (len > 0 && write(STDERR_FILENO, msg, (size_t)len) < 0) return;
        }
    }
}

int clock_gettime(clockid_t clock_id, struct timespec *result) {
    resolve();
    if (!next_clock_gettime) {
        errno = ENOSYS;
        return -1;
    }
    int status = next_clock_gettime(clock_id, result);
    if (status == 0 && (clock_id == CLOCK_REALTIME || clock_id == CLOCK_REALTIME_COARSE)) {
        refresh();
        result->tv_sec -= step_seconds;
    }
    return status;
}
