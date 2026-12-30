// Process-local offset in milliseconds. Use the kernel clock unchanged for timers.
#define _GNU_SOURCE
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

static const int64_t *offset;

__attribute__((constructor))
static void attach_clock(void) {
    unsetenv("LD_PRELOAD"); // no propagation to commands launched by the driver
    int fd = open("offset", O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        _exit(70);
    offset = mmap(NULL, sizeof(*offset), PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (offset == MAP_FAILED)
        _exit(71);
}

int clock_gettime(clockid_t clock, struct timespec *t) {
    int result = syscall(SYS_clock_gettime, clock, t);
    if (result == 0 && clock == CLOCK_REALTIME && offset) {
        int64_t ms = __atomic_load_n(offset, __ATOMIC_ACQUIRE);
        t->tv_sec += ms / 1000;
        t->tv_nsec += ms % 1000 * 1000000;
        if (t->tv_nsec >= 1000000000) {
            t->tv_sec++;
            t->tv_nsec -= 1000000000;
        }
    }
    return result;
}
