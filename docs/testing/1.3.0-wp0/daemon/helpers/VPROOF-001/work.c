/* Linux x86_64. This process stays alive across sleep and fork. */
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <unistd.h>

struct page { unsigned long tag, edit, rest[510]; };
_Static_assert(sizeof(struct page) == 4096, "page size");

int main(int argc, char **argv)
{
    if (argc != 2) return 1;
    const size_t gib = atoi(argv[1]);
    if (gib != 1 && gib != 4) return 1;
    const size_t bytes = gib << 30, pages = bytes / 4096;
    unsigned long seed, history[1024] = {0};
    if (getrandom(&seed, sizeof seed, 0) != sizeof seed) return 2;
    volatile struct page *ram = mmap(NULL, bytes, PROT_READ | PROT_WRITE,
                                    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (ram == MAP_FAILED) return 3;
    for (size_t i = 0; i < pages; i++) ram[i].tag = seed ^ i;
    unsigned long seq = 0, state = seed;
    setbuf(stdout, NULL);
    printf("LIVE %d %lx %zu\n", getpid(), seed, pages);
    char request[16];
    while (fgets(request, sizeof request, stdin)) {
        const unsigned long op = request[0];
        if (op == 's' || op == 'f' || op == 'v') {
            /* Sweep every page after a response and before the next pause.
               Each s or f changes a new contiguous 1/1024 of the pages. */
            size_t block = pages / 1024;
            for (size_t i = 0; i < pages; i++) {
                if (ram[i].tag != (seed ^ i) || ram[i].edit != history[i / block])
                    return 4;
            }
            if (op != 'v') {
                history[seq] = state;
                for (size_t i = seq * block; i < (seq + 1) * block; i++)
                    ram[i].edit = state;
                sync();
            }
        }
        size_t probe = (state >> 8) % pages;
        if (ram[probe].tag != (seed ^ probe)) return 5;
        if (++seq >= 1024) return 6;
        state = state * 33 + op;
        printf("OK %d %lu %lx\n", getpid(), seq, state);
    }
    return 7;
}
