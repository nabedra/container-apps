/* Memory workload for the VPOD-003 host-pressure trials.
 *
 * touch-pressure TARGET_MIB
 *   Idle until /tmp/go exists. Then touch 16 MiB per second until TARGET_MIB is resident and hold it.
 *   When /tmp/release exists, free everything and idle for good (the pressure this pod made is gone).
 * A replacement container starts without /tmp/go, so it stays idle: only the test starts pressure.
 */
#include <stdio.h>
#include <sys/mman.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

#define STEP (16UL * 1024 * 1024)
#define MAX_CHUNKS 4096

static int exists(const char *path) { return access(path, F_OK) == 0; }

int main(int argc, char **argv)
{
    const size_t page = (size_t)sysconf(_SC_PAGESIZE);
    if (argc != 2 || page == 0 || page > STEP)
        return 2;
    unsigned long target = strtoul(argv[1], NULL, 10) / 16;
    if (target > MAX_CHUNKS)
        return 2;
    static volatile unsigned char *chunks[MAX_CHUNKS];
    unsigned long held = 0;
    int started = 0, released = 0;
    struct timespec tick = {0, 100 * 1000 * 1000};
    unsigned long ticks = 0;

    printf("idle, target %lu MiB\n", target * 16);
    fflush(stdout);
    for (;;) {
        nanosleep(&tick, NULL);
        ticks++;
        if (!released && exists("/tmp/release")) {
            for (unsigned long i = 0; i < held; i++)
                munmap((void *)chunks[i], STEP);
            held = 0;
            released = 1;
            printf("released\n");
            fflush(stdout);
            continue;
        }
        if (released)
            continue;
        if (!started && exists("/tmp/go")) {
            started = 1;
            ticks = 0;
            printf("go\n");
            fflush(stdout);
        }
        if (started && ticks % 10 == 0 && held < target) {
            volatile unsigned char *region = mmap(NULL, STEP, PROT_READ | PROT_WRITE,
                                                  MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            if (region == MAP_FAILED)
                return 3;
            for (size_t j = 0; j < STEP; j += page)
                region[j] = 1;
            chunks[held++] = region;
            printf("touched %lu MiB\n", held * 16);
            fflush(stdout);
        }
    }
}
