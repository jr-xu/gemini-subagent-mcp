#ifdef __APPLE__
#define _DARWIN_UNLIMITED_GETGROUPS
#endif

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/event.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#ifndef GEMINI_SUBAGENT_DAEMON_BIN_LITERAL
#error "GEMINI_SUBAGENT_DAEMON_BIN_LITERAL must be defined at compile time"
#endif

static const char kPinnedDaemonBin[] = GEMINI_SUBAGENT_DAEMON_BIN_LITERAL;

#ifdef GEMINI_SUBAGENT_HELPER_BIN_LITERAL
static const char kPinnedHelperBin[] = GEMINI_SUBAGENT_HELPER_BIN_LITERAL;
#else
static const char kPinnedHelperBin[] = "";
#endif

// Allow an in-flight AX call (150 seconds) to finish and be accounted for.
#ifndef GEMINI_SUBAGENT_SHUTDOWN_GRACE_SEC
#define GEMINI_SUBAGENT_SHUTDOWN_GRACE_SEC 160
#endif

static const uint64_t kNanosecondsPerSecond = 1000000000;

extern char **environ;

static int caller_can_execute(const struct stat *st, uid_t uid) {
    if (uid == 0) return (st->st_mode & (S_IXUSR | S_IXGRP | S_IXOTH)) != 0;
    if (st->st_uid == uid) return (st->st_mode & S_IXUSR) != 0;
    int in_group = st->st_gid == getgid();
    if (!in_group) {
        int count = getgroups(0, NULL);
        if (count < 0) return 0;
        if (count == 0) return (st->st_mode & S_IXOTH) != 0;
        gid_t *groups = malloc((size_t)count * sizeof(*groups));
        if (!groups) return 0;
        int n = getgroups(count, groups);
        if (n < 0 || n > count) {
            free(groups);
            return 0;
        }
        for (int i = 0; i < n; ++i) {
            if (groups[i] == st->st_gid) {
                in_group = 1;
                break;
            }
        }
        free(groups);
    }
    return (st->st_mode & (in_group ? S_IXGRP : S_IXOTH)) != 0;
}

static int verify_pinned_binary(const char *path) {
    if (path[0] != '/') {
        fprintf(stderr, "gemini-subagent-launcher: pinned daemon path must be absolute\n");
        return 126;
    }
    int dir = open("/", O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
    if (dir < 0) return 126;
    uid_t uid = getuid();
    struct stat st;
    int rc = 126;
    if (fstat(dir, &st) != 0 || st.st_uid != 0 || (st.st_mode & 0022)) goto done;

    // Expand a root-owned system alias (e.g. /var -> private/var) only at /.
    // Walk the target from / as well, without following any further symlinks.
    char expanded[PATH_MAX], component[NAME_MAX + 1];
    const char *part = path + 1;
    const char *slash = strchr(part, '/');
    if (slash && (size_t)(slash - part) <= NAME_MAX) {
        memcpy(component, part, slash - part);
        component[slash - part] = '\0';
        if (fstatat(dir, component, &st, AT_SYMLINK_NOFOLLOW) == 0 && S_ISLNK(st.st_mode)) {
            if (st.st_uid != 0 || (st.st_mode & 0022)) goto done;
            ssize_t n = readlinkat(dir, component, expanded, sizeof(expanded));
            if (n <= 0 || (size_t)n >= sizeof(expanded)) goto done;
            expanded[n] = '\0';
            if (strlcat(expanded, slash, sizeof(expanded)) >= sizeof(expanded)) goto done;
            part = expanded + (expanded[0] == '/');
        }
    }

    const char *start = part;
    for (;;) {
        slash = strchr(part, '/');
        size_t len = slash ? (size_t)(slash - part) : strlen(part);
        if (!len || len > NAME_MAX) goto done;
        memcpy(component, part, len);
        component[len] = '\0';
        if (!strcmp(component, ".") || !strcmp(component, "..")) goto done;

        int flags = O_RDONLY | O_NOFOLLOW | (slash ? O_DIRECTORY : O_NONBLOCK);
        int fd = openat(dir, component, flags);
        if (fd < 0) {
            if (errno == ENOENT) rc = 127;
            goto done;
        }
        close(dir);
        dir = fd;
        if (fstat(fd, &st) != 0 || (st.st_uid != uid && st.st_uid != 0)) goto done;
        if (st.st_mode & (S_IWGRP | S_IWOTH)) {
            // Only the system sticky /private/tmp may precede a trusted private directory.
            if (!slash || !strchr(slash + 1, '/') || st.st_uid != 0 || !(st.st_mode & S_ISVTX) ||
                (size_t)(slash - start) != strlen("private/tmp") ||
                strncmp(start, "private/tmp/", strlen("private/tmp/")) != 0) goto done;
        }
        if (!slash) {
            if (S_ISREG(st.st_mode) && st.st_nlink == 1 && caller_can_execute(&st, uid)) rc = 0;
            break;
        }
        part = slash + 1;
    }
done:
    close(dir);
    if (rc != 0) fprintf(stderr, "%s: unsafe or missing pinned daemon path\n", path);
    return rc;
}

static int should_scrub_env_entry(const char *entry) {
    return strncmp(entry, "PATH=", sizeof("PATH")) == 0 ||
           strncmp(entry, "PYTHON", 6) == 0 ||
           strncmp(entry, "DYLD_", 5) == 0 ||
           strncmp(entry, "OPENSSL_", 8) == 0 ||
           strncmp(entry, "DEVELOPER_DIR=", sizeof("DEVELOPER_DIR")) == 0 ||
           strncmp(entry, "TOOLCHAINS=", sizeof("TOOLCHAINS")) == 0 ||
           strncmp(entry, "SDKROOT=", sizeof("SDKROOT")) == 0 ||
           strncmp(entry, "XCRUN_", 6) == 0 ||
           strncmp(entry, "SWIFT_", 6) == 0 ||
           strncmp(entry, "XCODE_", 6) == 0 ||
           strncmp(entry, "__PYVENV_LAUNCHER__=", sizeof("__PYVENV_LAUNCHER__")) == 0 ||
           strncmp(entry, "GEMINI_SUBAGENT_DAEMON_BIN=", sizeof("GEMINI_SUBAGENT_DAEMON_BIN")) == 0 ||
           strncmp(entry, "GEMINI_SUBAGENT_HELPER_BIN=", sizeof("GEMINI_SUBAGENT_HELPER_BIN")) == 0 ||
           strncmp(entry, "GEMINI_SUBAGENT_PLIST=", sizeof("GEMINI_SUBAGENT_PLIST")) == 0 ||
           strncmp(entry, "GEMINI_SUBAGENT_ACCOUNT_CONFIG=", sizeof("GEMINI_SUBAGENT_ACCOUNT_CONFIG")) == 0 ||
           strncmp(entry, "GEMINI_SUBAGENT_USER_ALIAS=", sizeof("GEMINI_SUBAGENT_USER_ALIAS")) == 0;
}

static int sanitize_environment(void) {
    // unsetenv may relocate environ and shifts the next entry into the same slot.
    for (size_t i = 0; environ && environ[i];) {
        const char *entry = environ[i];
        const char *eq = strchr(entry, '=');
        if (!eq || !should_scrub_env_entry(entry)) {
            ++i;
            continue;
        }
        char *name = strndup(entry, eq - entry);
        if (!name) return -1;
        int rc = unsetenv(name);
        free(name);
        if (rc != 0) {
            perror("unsetenv");
            return -1;
        }
    }
    if (setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin", 1) != 0) {
        perror("setenv");
        return -1;
    }
    if (kPinnedHelperBin[0] != '\0' && setenv("GEMINI_SUBAGENT_HELPER_BIN", kPinnedHelperBin, 1) != 0) {
        perror("setenv");
        return -1;
    }
    return 0;
}

static int exit_code_from_status(int status) {
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 1;
}

static int reap_blocking(pid_t pid, int *status_out) {
    int status = 0;
    for (;;) {
        pid_t r = waitpid(pid, &status, 0);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == pid && (WIFEXITED(status) || WIFSIGNALED(status))) {
            *status_out = status;
            return 0;
        }
    }
}

int main(int argc, char **argv) {
    (void)argc;
    (void)argv;

    if (sanitize_environment() != 0) return 1;

    // Keep handled signals blocked in the launcher and observe them synchronously via kqueue.
    // Unblock forwarded shutdown signals in the child mask so a blocked caller mask cannot stall shutdown.
    sigset_t blocked, original, child_mask;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGTERM);
    sigaddset(&blocked, SIGINT);
    sigaddset(&blocked, SIGHUP);

    int kq = kqueue();
    if (kq < 0) return 1;
    (void)fcntl(kq, F_SETFD, FD_CLOEXEC);

    struct kevent sig_evs[3];
    EV_SET(&sig_evs[0], SIGTERM, EVFILT_SIGNAL, EV_ADD | EV_ENABLE, 0, 0, NULL);
    EV_SET(&sig_evs[1], SIGINT, EVFILT_SIGNAL, EV_ADD | EV_ENABLE, 0, 0, NULL);
    EV_SET(&sig_evs[2], SIGHUP, EVFILT_SIGNAL, EV_ADD | EV_ENABLE, 0, 0, NULL);
    if (kevent(kq, sig_evs, 3, NULL, 0, NULL) < 0 ||
        sigprocmask(SIG_BLOCK, &blocked, &original) < 0) {
        close(kq);
        return 1;
    }

    child_mask = original;
    if (sigdelset(&child_mask, SIGTERM) != 0 ||
        sigdelset(&child_mask, SIGINT) != 0 ||
        sigdelset(&child_mask, SIGHUP) != 0) {
        close(kq);
        return 1;
    }

    posix_spawnattr_t attr;
    if (posix_spawnattr_init(&attr) != 0) {
        close(kq);
        return 1;
    }
    if (posix_spawnattr_setsigmask(&attr, &child_mask) != 0 ||
        posix_spawnattr_setsigdefault(&attr, &blocked) != 0 ||
        posix_spawnattr_setpgroup(&attr, 0) != 0 ||
        posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF | POSIX_SPAWN_SETPGROUP) != 0) {
        posix_spawnattr_destroy(&attr);
        close(kq);
        return 1;
    }

    char bin_arg[sizeof(kPinnedDaemonBin)];
    char subcmd_arg[] = "subagent-daemon";
    memcpy(bin_arg, kPinnedDaemonBin, sizeof(kPinnedDaemonBin));
    char *child_argv[3] = {bin_arg, subcmd_arg, NULL};

    // Keep the path walk next to spawn, after processing the caller's environment.
    int verify_rc = verify_pinned_binary(kPinnedDaemonBin);
    if (verify_rc != 0) {
        posix_spawnattr_destroy(&attr);
        close(kq);
        return verify_rc;
    }
    // A signal already pending on entry will not have generated a kqueue event.
    sigset_t pending;
    if (sigpending(&pending) < 0) {
        posix_spawnattr_destroy(&attr);
        close(kq);
        return 1;
    }
    for (size_t i = 0; i < 3; ++i) {
        int sig = (int)sig_evs[i].ident;
        if (sigismember(&pending, sig)) {
            posix_spawnattr_destroy(&attr);
            close(kq);
            return 128 + sig;
        }
    }
    pid_t pid = -1;
    int err = posix_spawn(&pid, kPinnedDaemonBin, NULL, &attr, child_argv, environ);
    posix_spawnattr_destroy(&attr);
    if (err != 0) {
        close(kq);
        errno = err;
        perror(kPinnedDaemonBin);
        return 127;
    }

    struct kevent proc_ev;
    EV_SET(&proc_ev, (uintptr_t)pid, EVFILT_PROC, EV_ADD | EV_ENABLE | EV_ONESHOT, NOTE_EXIT, 0, NULL);
    int status = 0;
    while (kevent(kq, &proc_ev, 1, NULL, 0, NULL) < 0) {
        if (errno == EINTR) continue;
        if (errno != ESRCH) goto monitor_failed;
        close(kq);
        if (reap_blocking(pid, &status) != 0) return 1;
        return exit_code_from_status(status);
    }

    uint64_t shutdown_deadline = 0;
    for (;;) {
        pid_t r = waitpid(pid, &status, WNOHANG);
        if (r == pid && (WIFEXITED(status) || WIFSIGNALED(status))) {
            close(kq);
            return exit_code_from_status(status);
        }
        if (r < 0 && errno != EINTR) {
            close(kq);
            return 1;
        }

        struct kevent events[4];
        struct timespec remaining;
        if (shutdown_deadline) {
            uint64_t now = clock_gettime_nsec_np(CLOCK_MONOTONIC);
            if (now >= shutdown_deadline) goto shutdown_timeout;
            uint64_t ns = shutdown_deadline - now;
            remaining.tv_sec = (time_t)(ns / kNanosecondsPerSecond);
            remaining.tv_nsec = (long)(ns % kNanosecondsPerSecond);
        }
        int n = kevent(kq, NULL, 0, events, 4, shutdown_deadline ? &remaining : NULL);
        if (n < 0) {
            if (errno == EINTR) continue;
            goto monitor_failed;
        }

        int proc_exited = 0;
        for (int i = 0; i < n; ++i) {
            if (events[i].flags & EV_ERROR) goto monitor_failed;
            if (events[i].filter == EVFILT_PROC) {
                proc_exited = 1;
            }
        }
        if (proc_exited) {
            close(kq);
            if (reap_blocking(pid, &status) != 0) return 1;
            return exit_code_from_status(status);
        }

        for (int i = 0; i < n; ++i) {
            if (events[i].filter != EVFILT_SIGNAL) continue;
            // Re-check child exit before forwarding; pid cannot be reused prior to waitpid().
            r = waitpid(pid, &status, WNOHANG);
            if (r == pid && (WIFEXITED(status) || WIFSIGNALED(status))) {
                close(kq);
                return exit_code_from_status(status);
            }
            if (r < 0 && errno != EINTR) {
                close(kq);
                return 1;
            }
            // Only the daemon should receive graceful shutdown signals. Do not
            // interrupt an AX send or extend the deadline on repeated signals.
            if (!shutdown_deadline) {
                shutdown_deadline = clock_gettime_nsec_np(CLOCK_MONOTONIC) +
                                    (uint64_t)GEMINI_SUBAGENT_SHUTDOWN_GRACE_SEC * kNanosecondsPerSecond;
            }
            (void)kill(pid, (int)events[i].ident);
        }
    }

shutdown_timeout:
    (void)kill(-pid, SIGKILL);
    close(kq);
    if (reap_blocking(pid, &status) != 0) return 1;
    return exit_code_from_status(status);

monitor_failed:
    (void)kill(-pid, SIGKILL);
    close(kq);
    (void)reap_blocking(pid, &status);
    return 1;
}
