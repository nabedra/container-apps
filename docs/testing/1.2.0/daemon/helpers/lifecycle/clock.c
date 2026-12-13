/* Test-process-only UTC override; never changes the host or Docker clocks. */
#define _GNU_SOURCE
#include <stdatomic.h>
#include <stdint.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

static _Atomic int64_t fixture_time_ms;

void nca_fixture_set_time_ms(int64_t at) {
    atomic_store(&fixture_time_ms, at);
}

int clock_gettime(clockid_t clock, struct timespec *instant) {
    int64_t ms = atomic_load(&fixture_time_ms);
    if (clock == CLOCK_REALTIME && ms > 0) {
        *instant = (struct timespec) {
            .tv_sec = ms / 1000,
            .tv_nsec = (ms % 1000) * 1000000,
        };
        return 0;
    }
    return syscall(SYS_clock_gettime, clock, instant);
}
