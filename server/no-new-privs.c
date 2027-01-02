/* The first process in Wolf on Docker Snap. Apply NoNewPrivs only after
 * entering Docker's AppArmor profile, before starting the actual command. */
#include <stdio.h>
#include <sys/prctl.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc < 2)
        return 2;
    if (prctl(PR_SET_NO_NEW_PRIVS, 1UL, 0UL, 0UL, 0UL) != 0 ||
        prctl(PR_GET_NO_NEW_PRIVS, 0UL, 0UL, 0UL, 0UL) != 1) {
        fputs("Unable to set NoNewPrivs for Wolf\n", stderr);
        return 126;
    }
    execvp(argv[1], argv + 1);
    perror("Unable to start the Wolf command");
    return 127;
}
