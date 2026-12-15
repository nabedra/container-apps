/* SEC-012: a fork bomb that stays in its container. It writes no file and opens no socket.
 * Every child only sleeps (pause). The parent forks without pause until fork fails, then keeps
 * trying every 2 ms, so the container sits at its process limit for as long as it runs.
 * Build: gcc -O2 -static -o bomb bomb.c */
#include <signal.h>
#include <time.h>
#include <unistd.h>

int main(void) {
    struct timespec pause_after_failure = {0, 2000000};
    for (;;) {
        pid_t pid = fork();
        if (pid == 0) {
            for (;;) pause();
        }
        if (pid < 0) nanosleep(&pause_after_failure, 0);
    }
}
