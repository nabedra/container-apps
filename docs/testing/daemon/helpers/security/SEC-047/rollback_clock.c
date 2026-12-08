/* Test-only process-local wall-clock rollback; CLOCK_BOOTTIME is untouched.
 * Build: cc -shared -fPIC -O2 -Wall -Wextra -Werror -o rollback_clock.so rollback_clock.c -ldl -pthread
 * Inject only into the isolated receiver's nca.service using LD_PRELOAD.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <pthread.h>
#include <time.h>
#include <unistd.h>

static pthread_once_t once = PTHREAD_ONCE_INIT;
static pthread_once_t notice_once = PTHREAD_ONCE_INIT;
static int (*next_clock_gettime)(clockid_t, struct timespec *);

static void resolve_clock(void) {
    *(void **)(&next_clock_gettime) = dlsym(RTLD_NEXT, "clock_gettime");
}

static void report_rollback(void) {
    static const char message[] = "SEC047 fixture: process realtime shifted backward 60 seconds\n";
    ssize_t written = write(STDERR_FILENO, message, sizeof(message) - 1);
    if (written < 0) return;
}

int clock_gettime(clockid_t clock_id, struct timespec *result) {
    pthread_once(&once, resolve_clock);
    if (!next_clock_gettime) {
        errno = ENOSYS;
        return -1;
    }
    int status = next_clock_gettime(clock_id, result);
    if (status == 0 && clock_id == CLOCK_REALTIME) {
        result->tv_sec -= 60;
        pthread_once(&notice_once, report_rollback);
    }
    return status;
}
