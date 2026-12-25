// Runs contact_mender.py as a child process. macOS ties the Contacts permission to
// this signed app, because a bare python started by launchd cannot ask for it.
#include <spawn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>

extern char **environ;

int main(int argc, char **argv) {
    char **args = calloc((size_t)argc + 2, sizeof(char *));
    if (!args) return 1;
    int n = 0;
    args[n++] = PYTHON;
    args[n++] = SCRIPT;
    for (int i = 1; i < argc; i++) args[n++] = argv[i];
    pid_t pid;
    int err = posix_spawn(&pid, PYTHON, NULL, NULL, args, environ);
    if (err) {
        fprintf(stderr, "could not start %s: %s\n", PYTHON, strerror(err));
        return 1;
    }
    int status;
    if (waitpid(pid, &status, 0) < 0) return 1;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}
