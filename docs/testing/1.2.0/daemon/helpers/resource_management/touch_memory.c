#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

int main(int argc, char **argv)
{
    const size_t step = 16 * 1024 * 1024;
    const size_t page = (size_t)sysconf(_SC_PAGESIZE);
    if (argc != 2 || page == 0 || page > step)
        return 2;
    const unsigned long steps = strtoul(argv[1], NULL, 10);
    for (unsigned long i = 0; i < steps; i++) {
        volatile unsigned char *region = malloc(step);
        if (region == NULL)
            return 3;
        for (size_t j = 0; j < step; j += page)
            region[j] = 1;
        printf("touched %lu MiB\n", (i + 1) * 16);
        fflush(stdout);
        sleep(1);
    }
    sleep(120);
    return 0;
}
