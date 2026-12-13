/* Move only the test nca service's wall clock, without changing its monotonic
 * timers, the fixture's Docker clocks, or the WSL host time. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

int clock_gettime(clockid_t clock_id, struct timespec *out)
{
    int result = syscall(SYS_clock_gettime, clock_id, out);
    if (result != 0 || clock_id != CLOCK_REALTIME)
        return result;

    int saved_errno = errno;
    int file = open("/var/lib/nca/vrun-clock-ms", O_RDONLY | O_CLOEXEC);
    if (file != -1) {
        char buffer[32];
        ssize_t bytes = read(file, buffer, sizeof(buffer) - 1);
        close(file);
        if (bytes > 0) {
            buffer[bytes] = 0;
            long long offset_ms = strtoll(buffer, NULL, 10);
            out->tv_sec += offset_ms / 1000;
            out->tv_nsec += (offset_ms % 1000) * 1000000;
            if (out->tv_nsec < 0) {
                --out->tv_sec;
                out->tv_nsec += 1000000000;
            } else if (out->tv_nsec >= 1000000000) {
                ++out->tv_sec;
                out->tv_nsec -= 1000000000;
            }
        }
    }
    errno = saved_errno;
    return result;
}
