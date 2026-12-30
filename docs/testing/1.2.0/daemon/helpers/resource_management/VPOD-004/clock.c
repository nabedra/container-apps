/* Test-process clocks. Only the worker recorder's elapsed-time reads are stepped. */
#define _GNU_SOURCE
#include <execinfo.h>
#include <link.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

struct text_range {
    uintptr_t begin;
    uintptr_t end;
};

static struct text_range metering[16];
static unsigned metering_len;
static uintptr_t executable;
static _Atomic int64_t real_ms;
static _Atomic int meter_enabled;

static int save_base(struct dl_phdr_info *info, size_t size, void *unused) {
    (void)size;
    (void)unused;
    executable = info->dlpi_addr;
    return 1;
}

void nca_fixture_set_time_ms(int64_t at) {
    atomic_store(&real_ms, at);
}

void nca_fixture_enable_meter_clock(void) {
    if (metering_len == 0) {
        dl_iterate_phdr(save_base, NULL);
        const char *entry = getenv("NCA_METERING_TEXT_RANGES");
        unsigned long begin, size;
        int consumed = 0;
        while (entry && sscanf(entry, "%lx:%lx,%n", &begin, &size, &consumed) == 2) {
            /* An empty range is a site that test-exec.sh did not find in the program. */
            if (!consumed || !size || metering_len == sizeof(metering) / sizeof(*metering)) abort();
            metering[metering_len++] = (struct text_range){begin, begin + size};
            entry += consumed;
        }
        if (!metering_len || *entry) abort();
    }
    atomic_store(&meter_enabled, 1);
}

static int recorder_instant(void) {
    void *stack[6];
    int count = backtrace(stack, sizeof(stack) / sizeof(*stack));
    /* The shim and the standard-library clock wrapper precede the Rust caller.
       A match above that caller could also capture a Tokio timer in that task. */
    for (int i = 1; i < count && i < 4; ++i) {
        uintptr_t caller = (uintptr_t)stack[i] - executable;
        for (unsigned j = 0; j < metering_len; ++j) {
            if (caller >= metering[j].begin && caller < metering[j].end) {
                return 1;
            }
        }
    }
    return 0;
}

int clock_gettime(clockid_t clock, struct timespec *instant) {
    int64_t ms = 0;
    if (clock == CLOCK_REALTIME) {
        ms = atomic_load(&real_ms);
    } else if (clock == CLOCK_MONOTONIC && atomic_load(&meter_enabled)) {
        if (recorder_instant()) ms = atomic_load(&real_ms);
    }
    if (ms > 0) {
        *instant = (struct timespec){
            .tv_sec = ms / 1000,
            .tv_nsec = (ms % 1000) * 1000000,
        };
        return 0;
    }
    return syscall(SYS_clock_gettime, clock, instant);
}
