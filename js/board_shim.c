/* js's board shim: preloaded (LD_PRELOAD) into every program a subagent's
 * tools start, it notes each file the program opens for writing, creates,
 * renames onto, removes or makes a directory at, one line per change
 * ("op<TAB>absolute path"), appended to the file JS_BOARD_WRITES names.
 * js reads those lines and posts the ones outside the subagent's folder to
 * its board (js/board_watch.py). It changes nothing the program does: every
 * call goes on to libc as it was made, and errno is kept. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

static __thread int busy;

#define REAL(name, ret, ...) \
    static ret (*real_##name)(__VA_ARGS__); \
    if (!real_##name) real_##name = (ret (*)(__VA_ARGS__))dlsym(RTLD_NEXT, #name)

static int raw_open(const char *path, int flags, mode_t mode) {
    static int (*next)(const char *, int, ...);
    if (!next) next = (int (*)(const char *, int, ...))dlsym(RTLD_NEXT, "open");
    return next ? next(path, flags, mode) : -1;
}

/* One line for the board, opened, written and closed each time: a program
 * that closes every descriptor it has never closes or reuses one of ours. */
static void note(const char *op, int dirfd, const char *path) {
    if (!path || !*path || busy) return;
    const char *log = getenv("JS_BOARD_WRITES");
    if (!log || !*log) return;
    busy = 1;
    int saved = errno;
    char base[PATH_MAX] = "";
    if (path[0] != '/') {
        if (dirfd == AT_FDCWD) {
            if (!getcwd(base, sizeof base)) base[0] = 0;
        } else {
            char link[64];
            snprintf(link, sizeof link, "/proc/self/fd/%d", dirfd);
            ssize_t n = readlink(link, base, sizeof base - 1);
            base[n > 0 ? n : 0] = 0;
        }
    }
    char line[PATH_MAX * 2 + 32];
    int n = snprintf(line, sizeof line, "%s\t%s%s%s\n", op, base, *base ? "/" : "", path);
    if (n > 0 && n < (int)sizeof line) {
        int fd = raw_open(log, O_WRONLY | O_APPEND | O_CLOEXEC, 0);
        if (fd >= 0) {
            ssize_t ignored = write(fd, line, (size_t)n);
            (void)ignored;
            close(fd);
        }
    }
    errno = saved;
    busy = 0;
}

static int writes(int flags) {
    return (flags & (O_WRONLY | O_RDWR | O_CREAT | O_TRUNC | O_APPEND)) != 0;
}

static mode_t mode_of(int flags, va_list ap) {
    return (flags & O_CREAT) || (flags & __O_TMPFILE) == __O_TMPFILE ? (mode_t)va_arg(ap, int) : 0;
}

#define OPEN(name)                                                  \
    int name(const char *path, int flags, ...) {                    \
        va_list ap; va_start(ap, flags);                            \
        mode_t mode = mode_of(flags, ap); va_end(ap);               \
        REAL(name, int, const char *, int, ...);                    \
        int fd = real_##name(path, flags, mode);                    \
        if (fd >= 0 && writes(flags)) note("write", AT_FDCWD, path); \
        return fd;                                                  \
    }
OPEN(open)
OPEN(open64)

#define OPENAT(name)                                                \
    int name(int dirfd, const char *path, int flags, ...) {         \
        va_list ap; va_start(ap, flags);                            \
        mode_t mode = mode_of(flags, ap); va_end(ap);               \
        REAL(name, int, int, const char *, int, ...);               \
        int fd = real_##name(dirfd, path, flags, mode);             \
        if (fd >= 0 && writes(flags)) note("write", dirfd, path);   \
        return fd;                                                  \
    }
OPENAT(openat)
OPENAT(openat64)

#define CHECKED(name)                                               \
    int name(const char *path, int flags) {                         \
        REAL(name, int, const char *, int);                         \
        int fd = real_##name(path, flags);                          \
        if (fd >= 0 && writes(flags)) note("write", AT_FDCWD, path); \
        return fd;                                                  \
    }
CHECKED(__open_2)
CHECKED(__open64_2)

#define CREAT(name)                                                 \
    int name(const char *path, mode_t mode) {                       \
        REAL(name, int, const char *, mode_t);                      \
        int fd = real_##name(path, mode);                           \
        if (fd >= 0) note("write", AT_FDCWD, path);                 \
        return fd;                                                  \
    }
CREAT(creat)
CREAT(creat64)

static int writing_mode(const char *mode) {
    return mode && (strchr(mode, 'w') || strchr(mode, 'a') || strchr(mode, '+'));
}

#define FOPEN(name)                                                 \
    FILE *name(const char *path, const char *mode) {                \
        REAL(name, FILE *, const char *, const char *);             \
        FILE *f = real_##name(path, mode);                          \
        if (f && writing_mode(mode)) note("write", AT_FDCWD, path); \
        return f;                                                   \
    }
FOPEN(fopen)
FOPEN(fopen64)

#define FREOPEN(name)                                                         \
    FILE *name(const char *path, const char *mode, FILE *stream) {            \
        REAL(name, FILE *, const char *, const char *, FILE *);               \
        FILE *f = real_##name(path, mode, stream);                            \
        if (f && path && writing_mode(mode)) note("write", AT_FDCWD, path);   \
        return f;                                                             \
    }
FREOPEN(freopen)
FREOPEN(freopen64)

int rename(const char *from, const char *to) {
    REAL(rename, int, const char *, const char *);
    int r = real_rename(from, to);
    if (r == 0) note("write", AT_FDCWD, to);
    return r;
}

int renameat(int fromfd, const char *from, int tofd, const char *to) {
    REAL(renameat, int, int, const char *, int, const char *);
    int r = real_renameat(fromfd, from, tofd, to);
    if (r == 0) note("write", tofd, to);
    return r;
}

int renameat2(int fromfd, const char *from, int tofd, const char *to, unsigned int flags) {
    REAL(renameat2, int, int, const char *, int, const char *, unsigned int);
    int r = real_renameat2(fromfd, from, tofd, to, flags);
    if (r == 0) note("write", tofd, to);
    return r;
}

int link(const char *from, const char *to) {
    REAL(link, int, const char *, const char *);
    int r = real_link(from, to);
    if (r == 0) note("write", AT_FDCWD, to);
    return r;
}

int linkat(int fromfd, const char *from, int tofd, const char *to, int flags) {
    REAL(linkat, int, int, const char *, int, const char *, int);
    int r = real_linkat(fromfd, from, tofd, to, flags);
    if (r == 0) note("write", tofd, to);
    return r;
}

int symlink(const char *target, const char *path) {
    REAL(symlink, int, const char *, const char *);
    int r = real_symlink(target, path);
    if (r == 0) note("write", AT_FDCWD, path);
    return r;
}

int symlinkat(const char *target, int dirfd, const char *path) {
    REAL(symlinkat, int, const char *, int, const char *);
    int r = real_symlinkat(target, dirfd, path);
    if (r == 0) note("write", dirfd, path);
    return r;
}

int truncate(const char *path, off_t length) {
    REAL(truncate, int, const char *, off_t);
    int r = real_truncate(path, length);
    if (r == 0) note("write", AT_FDCWD, path);
    return r;
}

int unlink(const char *path) {
    REAL(unlink, int, const char *);
    int r = real_unlink(path);
    if (r == 0) note("remove", AT_FDCWD, path);
    return r;
}

int unlinkat(int dirfd, const char *path, int flags) {
    REAL(unlinkat, int, int, const char *, int);
    int r = real_unlinkat(dirfd, path, flags);
    if (r == 0) note("remove", dirfd, path);
    return r;
}

int rmdir(const char *path) {
    REAL(rmdir, int, const char *);
    int r = real_rmdir(path);
    if (r == 0) note("remove", AT_FDCWD, path);
    return r;
}

int mkdir(const char *path, mode_t mode) {
    REAL(mkdir, int, const char *, mode_t);
    int r = real_mkdir(path, mode);
    if (r == 0) note("mkdir", AT_FDCWD, path);
    return r;
}

int mkdirat(int dirfd, const char *path, mode_t mode) {
    REAL(mkdirat, int, int, const char *, mode_t);
    int r = real_mkdirat(dirfd, path, mode);
    if (r == 0) note("mkdir", dirfd, path);
    return r;
}
