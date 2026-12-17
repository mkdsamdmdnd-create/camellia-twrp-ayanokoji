/*
 * flash_folder.c - flash every *.img in a folder to its matching partition.
 *
 * Usage:
 *   flash_folder scan  [--root DIR] [--slot _a|_b] [--verbose] <folder>
 *   flash_folder flash [--root DIR] [--slot _a|_b] [--jobs N] [--verbose]
 *                      [--allow-overlap] <folder>
 *   flash_folder --version
 *
 * scan resolves each image to a block device, parses Android sparse images,
 * checks the target size and read-only state, and prints the mapping.  It
 * writes nothing.  flash does the same scan and then writes every image with
 * an 8-worker chunk queue: all raw write extents are sliced into 4 MiB chunks
 * and put in one shared queue, so a worker that finishes a small image pulls
 * chunks from a large one immediately.
 *
 * The tool is freestanding on device (raw AArch64 syscalls, clone threads and
 * futex) and portable POSIX + pthreads when built with -DFF_HOST for the
 * offline test.  -D__ANDROID_BUILD__ also selects the POSIX path.
 */

#if defined(FF_HOST) || defined(__ANDROID_BUILD__)
#define FF_POSIX 1
#endif

#ifdef FF_POSIX
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <errno.h>
#include <unistd.h>
#include <fcntl.h>
#include <dirent.h>
#include <pthread.h>
#include <sys/stat.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/statvfs.h>
#include <time.h>
#else
#include <stdint.h>
#include <stddef.h>
#endif

typedef uint8_t u8;
typedef uint16_t u16;
typedef uint32_t u32;
typedef uint64_t u64;
typedef int64_t i64;

#define FF_VERSION "flash_folder 1.0 (camellia)"
#define FF_CHUNK (4U * 1024U * 1024U)
#define FF_MAX_WORKERS 8
#define FF_MAX_JOBS 64
#define FF_MAX_FILES 256
#define FF_NAME_MAX 256
#define FF_PATH_MAX 1024
#define FF_MAX_SKIPPED 256

#define FF_SPARSE_MAGIC 0xED26FF3AU
#define FF_CHUNK_RAW 0xCAC1U
#define FF_CHUNK_FILL 0xCAC2U
#define FF_CHUNK_DONT_CARE 0xCAC3U
#define FF_CHUNK_CRC32 0xCAC4U

#define FF_BLKGETSIZE64 0x80081272UL
#define FF_S_IFMT 0170000U
#define FF_S_IFDIR 0040000U
#define FF_S_IFREG 0100000U

/* ---------------- freestanding syscalls ---------------- */
#ifndef FF_POSIX

#define SYS_ioctl 29
#define SYS_openat 56
#define SYS_close 57
#define SYS_lseek 62
#define SYS_read 63
#define SYS_write 64
#define SYS_pread64 67
#define SYS_pwrite64 68
#define SYS_fstat 80
#define SYS_fsync 82
#define SYS_fdatasync 83
#define SYS_exit 93
#define SYS_statfs 43
#define SYS_futex 98
#define SYS_clock_gettime 113
#define SYS_getdents64 61
#define SYS_readlinkat 78
#define SYS_munmap 215
#define SYS_clone 220
#define SYS_execve 221
#define SYS_mmap 222
#define SYS_fadvise64 223
#define SYS_wait4 260

#define AT_FDCWD (-100)
#define O_RDONLY 0
#define O_RDWR 2
#define O_DIRECTORY 00200000
#define SEEK_END 2
#define PROT_READ 1
#define PROT_WRITE 2
#define MAP_PRIVATE 2
#define MAP_ANONYMOUS 0x20
#define SIGCHLD 17
#define CLOCK_MONOTONIC 1
#define FUTEX_WAIT 0
#define FUTEX_WAKE 1
#define S_IFMT 0170000
#define S_IFBLK 0060000

static inline i64 sc6(i64 n, i64 a0, i64 a1, i64 a2, i64 a3, i64 a4, i64 a5) {
    register i64 x8 __asm__("x8") = n;
    register i64 x0 __asm__("x0") = a0;
    register i64 x1 __asm__("x1") = a1;
    register i64 x2 __asm__("x2") = a2;
    register i64 x3 __asm__("x3") = a3;
    register i64 x4 __asm__("x4") = a4;
    register i64 x5 __asm__("x5") = a5;
    __asm__ volatile("svc #0"
                     : "+r"(x0)
                     : "r"(x8), "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5)
                     : "memory");
    return x0;
}

static void ff_exit(int code) {
    sc6(SYS_exit, code, 0, 0, 0, 0, 0);
    for (;;) { }
}

void *memcpy(void *dst, const void *src, size_t n) {
    u8 *d = (u8 *)dst;
    const u8 *s = (const u8 *)src;
    while (n--) *d++ = *s++;
    return dst;
}

void *memset(void *dst, int v, size_t n) {
    u8 *d = (u8 *)dst;
    while (n--) *d++ = (u8)v;
    return dst;
}

void *memmove(void *dst, const void *src, size_t n) {
    u8 *d = (u8 *)dst;
    const u8 *s = (const u8 *)src;
    if (d < s) {
        while (n--) *d++ = *s++;
    } else {
        d += n;
        s += n;
        while (n--) *--d = *--s;
    }
    return dst;
}

int memcmp(const void *a, const void *b, size_t n) {
    const u8 *x = (const u8 *)a;
    const u8 *y = (const u8 *)b;
    while (n--) {
        if (*x != *y) return (int)*x - (int)*y;
        x++;
        y++;
    }
    return 0;
}

#endif /* !FF_POSIX */

/* ---------------- small helpers ---------------- */

static size_t ff_strlen(const char *s) {
    size_t n = 0;
    while (s[n]) n++;
    return n;
}

static int ff_strcmp(const char *a, const char *b) {
    while (*a && *a == *b) { a++; b++; }
    return (int)(u8)*a - (int)(u8)*b;
}

static int ff_strncmp(const char *a, const char *b, size_t n) {
    while (n && *a && *a == *b) { a++; b++; n--; }
    if (!n) return 0;
    return (int)(u8)*a - (int)(u8)*b;
}

static char ff_lower(char c) {
    return (c >= 'A' && c <= 'Z') ? (char)(c - 'A' + 'a') : c;
}

static int ff_strcmp_ci(const char *a, const char *b) {
    while (*a && ff_lower(*a) == ff_lower(*b)) { a++; b++; }
    return (int)(u8)ff_lower(*a) - (int)(u8)ff_lower(*b);
}

static void ff_copy(char *dst, size_t cap, const char *src) {
    size_t i = 0;
    if (!cap) return;
    while (src[i] && i + 1 < cap) { dst[i] = src[i]; i++; }
    dst[i] = 0;
}

static int ff_ends_with_ci(const char *s, const char *suffix) {
    size_t sl = ff_strlen(s), fl = ff_strlen(suffix);
    if (fl > sl) return 0;
    return ff_strcmp_ci(s + sl - fl, suffix) == 0;
}

static int ff_has_slot_suffix(const char *s) {
    size_t n = ff_strlen(s);
    if (n < 2) return 0;
    return s[n - 2] == '_' && (s[n - 1] == 'a' || s[n - 1] == 'b');
}

static void ff_lower_copy(char *dst, size_t cap, const char *src) {
    size_t i = 0;
    if (!cap) return;
    while (src[i] && i + 1 < cap) { dst[i] = ff_lower(src[i]); i++; }
    dst[i] = 0;
}

static const char *ff_basename(const char *p) {
    const char *b = p;
    while (*p) { if (*p == '/') b = p + 1; p++; }
    return b;
}

/* Base partition name: strip a trailing _a/_b. */
static void ff_base_name(char *dst, size_t cap, const char *name) {
    ff_copy(dst, cap, name);
    size_t n = ff_strlen(dst);
    if (n > 2 && dst[n - 2] == '_' && (dst[n - 1] == 'a' || dst[n - 1] == 'b'))
        dst[n - 2] = 0;
}

static int ff_is_excluded(const char *name) {
    char base[FF_NAME_MAX];
    ff_base_name(base, sizeof(base), name);
    return ff_strcmp_ci(base, "userdata") == 0 || ff_strcmp_ci(base, "metadata") == 0;
}

static int ff_is_super(const char *name) {
    char base[FF_NAME_MAX];
    ff_base_name(base, sizeof(base), name);
    return ff_strcmp_ci(base, "super") == 0;
}

static int ff_is_vbmeta(const char *name) {
    char base[FF_NAME_MAX];
    ff_base_name(base, sizeof(base), name);
    return ff_strncmp(base, "vbmeta", 6) == 0;
}

/* Partitions that must never be written from a script or folder batch. */
static int ff_is_protected_part(const char *name) {
    char base[FF_NAME_MAX];
    ff_base_name(base, sizeof(base), name);
    static const char *const blocked[] = {
        "preloader", "preloader2", "seccfg", "nvram", "nvdata",
        "protect1", "protect2", "persist", "proinfo", "efuse", 0
    };
    for (int i = 0; blocked[i]; i++)
        if (ff_strcmp_ci(base, blocked[i]) == 0) return 1;
    if (ff_strlen(base) >= 10 &&
        (base[0] == 'p' || base[0] == 'P') &&
        (base[1] == 'r' || base[1] == 'R') &&
        (base[2] == 'e' || base[2] == 'E') &&
        (base[3] == 'l' || base[3] == 'L') &&
        (base[4] == 'o' || base[4] == 'O') &&
        (base[5] == 'a' || base[5] == 'A') &&
        (base[6] == 'd' || base[6] == 'D') &&
        (base[7] == 'e' || base[7] == 'E') &&
        (base[8] == 'r' || base[8] == 'R') &&
        base[9] == '_') return 1;
    return 0;
}

static int ff_contains_ci(const char *hay, const char *needle) {
    size_t nl = ff_strlen(needle);
    if (!nl) return 1;
    for (; *hay; hay++) {
        size_t i = 0;
        while (i < nl && hay[i] && ff_lower(hay[i]) == ff_lower(needle[i])) i++;
        if (i == nl) return 1;
    }
    return 0;
}

/* ---------------- output ---------------- */

static void ff_write_all(int fd, const char *s, size_t n) {
#ifdef FF_POSIX
    (void)fd;
    fwrite(s, 1, n, fd == 2 ? stderr : stdout);
    fflush(fd == 2 ? stderr : stdout);
#else
    while (n) {
        i64 r = sc6(SYS_write, fd, (i64)s, (i64)n, 0, 0, 0);
        if (r <= 0) break;
        s += r;
        n -= (size_t)r;
    }
#endif
}

static void ff_print(const char *s) { ff_write_all(1, s, ff_strlen(s)); }
static void ff_eprint(const char *s) { ff_write_all(2, s, ff_strlen(s)); }

static void ff_print_u64(u64 v) {
    char b[24];
    int n = 0;
    if (!v) b[n++] = '0';
    while (v) { b[n++] = (char)('0' + (v % 10)); v /= 10; }
    char o[24];
    int j = 0;
    while (n) o[j++] = b[--n];
    o[j] = 0;
    ff_print(o);
}

static void ff_print_size(u64 bytes) {
    u64 mib = bytes >> 20;
    u64 frac = ((bytes & 0xFFFFFULL) * 10ULL) >> 20;
    ff_print_u64(mib);
    ff_print(".");
    ff_print_u64(frac);
    ff_print(" MiB");
}

static void ff_print_secs(u64 ms) {
    ff_print_u64(ms / 1000ULL);
    ff_print(".");
    ff_print_u64((ms % 1000ULL) / 100ULL);
    ff_print(" s");
}

static void ff_print_speed(u64 bytes, u64 ms) {
    if (ms == 0) ms = 1;
    u64 mib10 = (bytes * 10ULL) / (ms * 1048576ULL / 1000ULL);
    ff_print_u64(mib10 / 10ULL);
    ff_print(".");
    ff_print_u64(mib10 % 10ULL);
    ff_print(" MiB/s");
}

/* ---------------- buffer builder ---------------- */

typedef struct {
    char *buf;
    size_t cap;
    size_t len;
} ff_buf;

static void ff_buf_init(ff_buf *b, char *buf, size_t cap) {
    b->buf = buf;
    b->cap = cap;
    b->len = 0;
    if (cap) buf[0] = 0;
}

static void ff_buf_str(ff_buf *b, const char *s) {
    while (*s && b->len + 1 < b->cap) b->buf[b->len++] = *s++;
    if (b->cap) b->buf[b->len] = 0;
}

static void ff_buf_u64(ff_buf *b, u64 v) {
    char t[24];
    int n = 0;
    if (!v) t[n++] = '0';
    while (v) { t[n++] = (char)('0' + (v % 10)); v /= 10; }
    while (n > 0 && b->len + 1 < b->cap) b->buf[b->len++] = t[--n];
    if (b->cap) b->buf[b->len] = 0;
}

static void ff_join_path(char *out, size_t cap, const char *a, const char *b) {
    ff_buf x;
    ff_buf_init(&x, out, cap);
    ff_buf_str(&x, a);
    if (x.len && x.buf[x.len - 1] != '/') ff_buf_str(&x, "/");
    ff_buf_str(&x, b);
}

/* ---------------- file helpers ---------------- */

#ifdef FF_POSIX

static int ff_open_ro(const char *p) { return open(p, O_RDONLY); }
static int ff_open_rw(const char *p) { return open(p, O_RDWR); }
static int ff_close(int fd) { return close(fd); }
static i64 ff_pread(int fd, void *b, size_t n, u64 off) { return (i64)pread(fd, b, n, (off_t)off); }
static i64 ff_pwrite(int fd, const void *b, size_t n, u64 off) { return (i64)pwrite(fd, b, n, (off_t)off); }
static int ff_fsync(int fd) {
    while (fsync(fd) != 0) { if (errno == EINTR) continue; return -1; }
    return 0;
}
static int ff_fdatasync(int fd) {
    while (fdatasync(fd) != 0) { if (errno == EINTR) continue; return -1; }
    return 0;
}
static void ff_drop_cache(int fd, u64 off, u64 len) {
#ifdef POSIX_FADV_DONTNEED
    (void)posix_fadvise(fd, (off_t)off, (off_t)len, POSIX_FADV_DONTNEED);
#else
    (void)fd; (void)off; (void)len;
#endif
}
static i64 ff_lseek(int fd, i64 off, int wh) { return (i64)lseek(fd, (off_t)off, wh); }

static u64 ff_size(int fd) {
    u64 sz = 0;
    if (ioctl(fd, FF_BLKGETSIZE64, &sz) == 0 && sz > 0) return sz;
    i64 e = ff_lseek(fd, 0, SEEK_END);
    return e > 0 ? (u64)e : 0;
}

static int ff_is_block(int fd) {
    struct stat st;
    if (fstat(fd, &st) != 0) return 0;
    return S_ISBLK(st.st_mode) ? 1 : 0;
}

static u32 ff_path_mode(const char *p) {
    struct stat st;
    if (stat(p, &st) != 0) return 0;
    return (u32)st.st_mode;
}

static int ff_readlink(const char *p, char *buf, size_t n) {
    ssize_t r = readlink(p, buf, n - 1);
    if (r < 0) return -1;
    buf[r] = 0;
    return (int)r;
}

static int ff_exists(const char *p) { return access(p, F_OK) == 0; }

static int ff_read_file(const char *p, char *buf, size_t cap) {
    int fd = ff_open_ro(p);
    if (fd < 0) return -1;
    i64 n = ff_pread(fd, buf, cap, 0);
    ff_close(fd);
    return n < 0 ? -1 : (int)n;
}

static int ff_list_dir(const char *dir, char names[][FF_NAME_MAX], int max) {
    DIR *d = opendir(dir);
    if (!d) return -1;
    int n = 0;
    struct dirent *e;
    while ((e = readdir(d)) != NULL && n < max) {
        if (e->d_name[0] == '.') continue;
        ff_copy(names[n], FF_NAME_MAX, e->d_name);
        n++;
    }
    closedir(d);
    return n;
}

static u64 ff_now_ns(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (u64)ts.tv_sec * 1000000000ULL + (u64)ts.tv_nsec;
}

static u64 ff_now_ms(void) { return ff_now_ns() / 1000000ULL; }

static int ff_run_shell(const char *cmd) {
    int rc = system(cmd);
    return rc == 0 ? 0 : -1;
}

static void *ff_alloc(size_t n) { return calloc(1, n); }
static void ff_free(void *p, size_t n) { (void)n; free(p); }

#else /* freestanding */

static int ff_open_ro(const char *p) {
    return (int)sc6(SYS_openat, AT_FDCWD, (i64)p, O_RDONLY, 0, 0, 0);
}

static int ff_open_rw(const char *p) {
    return (int)sc6(SYS_openat, AT_FDCWD, (i64)p, O_RDWR, 0, 0, 0);
}

static int ff_close(int fd) { return (int)sc6(SYS_close, fd, 0, 0, 0, 0, 0); }

static i64 ff_pread(int fd, void *b, size_t n, u64 off) {
    return sc6(SYS_pread64, fd, (i64)b, (i64)n, (i64)off, 0, 0);
}

static i64 ff_pwrite(int fd, const void *b, size_t n, u64 off) {
    return sc6(SYS_pwrite64, fd, (i64)b, (i64)n, (i64)off, 0, 0);
}

static int ff_fsync(int fd) {
    for (;;) {
        i64 r = sc6(SYS_fsync, fd, 0, 0, 0, 0, 0);
        if (r == -4) continue;
        return (int)r;
    }
}

static int ff_fdatasync(int fd) {
    for (;;) {
        i64 r = sc6(SYS_fdatasync, fd, 0, 0, 0, 0, 0);
        if (r == -4) continue;
        return (int)r;
    }
}

static void ff_drop_cache(int fd, u64 off, u64 len) {
    (void)sc6(SYS_fadvise64, fd, (i64)off, (i64)len, 4 /* POSIX_FADV_DONTNEED */, 0, 0);
}

static i64 ff_lseek(int fd, i64 off, int wh) {
    return sc6(SYS_lseek, fd, off, wh, 0, 0, 0);
}

static u64 ff_size(int fd) {
    u64 sz = 0;
    if (sc6(SYS_ioctl, fd, FF_BLKGETSIZE64, (i64)&sz, 0, 0, 0) == 0 && sz > 0) return sz;
    i64 e = ff_lseek(fd, 0, SEEK_END);
    return e > 0 ? (u64)e : 0;
}

static int ff_is_block(int fd) {
    u8 st[128];
    if (sc6(SYS_fstat, fd, (i64)st, 0, 0, 0, 0) != 0) return 0;
    u32 mode = (u32)st[16] | ((u32)st[17] << 8) | ((u32)st[18] << 16) | ((u32)st[19] << 24);
    return (mode & S_IFMT) == S_IFBLK ? 1 : 0;
}

static u32 ff_path_mode(const char *p) {
    int fd = ff_open_ro(p);
    if (fd < 0) return 0;
    u8 st[128];
    u32 mode = 0;
    if (sc6(SYS_fstat, fd, (i64)st, 0, 0, 0, 0) == 0)
        mode = (u32)st[16] | ((u32)st[17] << 8) | ((u32)st[18] << 16) | ((u32)st[19] << 24);
    ff_close(fd);
    return mode;
}

static int ff_readlink(const char *p, char *buf, size_t n) {
    i64 r = sc6(SYS_readlinkat, AT_FDCWD, (i64)p, (i64)buf, (i64)(n - 1), 0, 0);
    if (r < 0) return -1;
    buf[r] = 0;
    return (int)r;
}

static int ff_exists(const char *p) {
    int fd = ff_open_ro(p);
    if (fd < 0) return 0;
    ff_close(fd);
    return 1;
}

static int ff_read_file(const char *p, char *buf, size_t cap) {
    int fd = ff_open_ro(p);
    if (fd < 0) return -1;
    i64 n = ff_pread(fd, buf, cap, 0);
    ff_close(fd);
    return n < 0 ? -1 : (int)n;
}

static int ff_list_dir(const char *dir, char names[][FF_NAME_MAX], int max) {
    int fd = (int)sc6(SYS_openat, AT_FDCWD, (i64)dir, O_RDONLY | O_DIRECTORY, 0, 0, 0);
    if (fd < 0) return -1;
    char buf[4096];
    int n = 0;
    for (;;) {
        i64 r = sc6(SYS_getdents64, fd, (i64)buf, (i64)sizeof(buf), 0, 0, 0);
        if (r <= 0) break;
        i64 off = 0;
        while (off < r && n < max) {
            u16 reclen = (u16)((u8)buf[off + 16] | ((u8)buf[off + 17] << 8));
            const char *nm = buf + off + 19;
            if (reclen == 0) break;
            if (nm[0] != '.') {
                ff_copy(names[n], FF_NAME_MAX, nm);
                n++;
            }
            off += reclen;
        }
    }
    ff_close(fd);
    return n;
}

static u64 ff_now_ns(void) {
    i64 ts[2] = {0, 0};
    if (sc6(SYS_clock_gettime, CLOCK_MONOTONIC, (i64)ts, 0, 0, 0, 0) != 0) return 0;
    return (u64)ts[0] * 1000000000ULL + (u64)ts[1];
}

static u64 ff_now_ms(void) { return ff_now_ns() / 1000000ULL; }

static int ff_run_shell(const char *cmd) {
    char *argv[] = { (char *)"/system/bin/sh", (char *)"-c", (char *)cmd, NULL };
    char *envp[] = { (char *)"PATH=/sbin:/system/bin:/system/xbin", NULL };
    i64 pid = sc6(SYS_clone, SIGCHLD, 0, 0, 0, 0, 0);
    if (pid == 0) {
        sc6(SYS_execve, (i64)argv[0], (i64)argv, (i64)envp, 0, 0, 0);
        ff_exit(127);
    }
    if (pid < 0) return -1;
    int st = 0;
    i64 r;
    do { r = sc6(SYS_wait4, pid, (i64)&st, 0, 0, 0, 0); } while (r == -4);
    if (r < 0) return -1;
    return ((st >> 8) & 0xff) == 0 ? 0 : -1;
}

static void *ff_alloc(size_t n) {
    size_t sz = (n + 4095U) & ~(size_t)4095U;
    i64 r = sc6(SYS_mmap, 0, (i64)sz, PROT_READ | PROT_WRITE,
                MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (r < 0) return NULL;
    return (void *)r;
}

static void ff_free(void *p, size_t n) {
    size_t sz = (n + 4095U) & ~(size_t)4095U;
    if (p) sc6(SYS_munmap, (i64)p, (i64)sz, 0, 0, 0, 0);
}

#endif /* FF_POSIX */

static int ff_pread_full(int fd, void *buf, size_t n, u64 off) {
    u8 *p = (u8 *)buf;
    while (n) {
        i64 r = ff_pread(fd, p, n, off);
#ifdef FF_POSIX
        if (r < 0 && errno == EINTR) continue;
#else
        if (r == -4) continue;
#endif
        if (r <= 0) return -1;
        p += r;
        off += (u64)r;
        n -= (size_t)r;
    }
    return 0;
}

static int ff_pwrite_full(int fd, const void *buf, size_t n, u64 off) {
    const u8 *p = (const u8 *)buf;
    while (n) {
        i64 r = ff_pwrite(fd, p, n, off);
#ifdef FF_POSIX
        if (r < 0 && errno == EINTR) continue;
#else
        if (r == -4) continue;
#endif
        if (r <= 0) return -1;
        p += r;
        off += (u64)r;
        n -= (size_t)r;
    }
    return 0;
}

/* ---------------- threads ---------------- */

#ifdef FF_POSIX

typedef struct {
    void (*fn)(void *);
    void *arg;
} ff_start_t;

typedef struct {
    pthread_t t;
    ff_start_t start;
} ff_thread;

typedef struct {
    pthread_mutex_t m;
} ff_mutex;

static void *ff_posix_entry(void *p) {
    ff_start_t *s = (ff_start_t *)p;
    s->fn(s->arg);
    return NULL;
}

static int ff_thread_create(ff_thread *t, void (*fn)(void *), void *arg) {
    t->start.fn = fn;
    t->start.arg = arg;
    return pthread_create(&t->t, NULL, ff_posix_entry, &t->start) == 0 ? 0 : -1;
}

static void ff_thread_join(ff_thread *t) { pthread_join(t->t, NULL); }

static void ff_mutex_init(ff_mutex *m) { pthread_mutex_init(&m->m, NULL); }
static void ff_mutex_lock(ff_mutex *m) { pthread_mutex_lock(&m->m); }
static void ff_mutex_unlock(ff_mutex *m) { pthread_mutex_unlock(&m->m); }

#else /* freestanding clone threads */

typedef struct {
    void (*fn)(void *);
    void *arg;
    volatile int *done;
} ff_start_t;

typedef struct {
    int tid;
    void *stack;
    size_t stack_sz;
    volatile int done;
    ff_start_t start;
} ff_thread;

typedef struct {
    int v;
} ff_mutex;

#define FF_CLONE_FLAGS (0x00000100U | 0x00000200U | 0x00000400U | 0x00000800U | \
                        0x00010000U | 0x00040000U)

static void ff_futex_wake(int *addr);

__attribute__((used, noinline)) static void ff_thread_entry(void *arg) {
    ff_start_t *s = (ff_start_t *)arg;
    s->fn(s->arg);
    __atomic_store_n(s->done, 1, __ATOMIC_RELEASE);
    ff_futex_wake((int *)s->done);
    ff_exit(0);
}

__asm__(
    ".text\n"
    ".global ff_clone_entry\n"
    ".type ff_clone_entry, %function\n"
    "ff_clone_entry:\n"
    "  mov x8, #220\n"
    "  svc #0\n"
    "  cbnz x0, 1f\n"
    "  mov x0, x5\n"
    "  bl ff_thread_entry\n"
    "  mov x8, #93\n"
    "  svc #0\n"
    "1:\n"
    "  ret\n"
    ".size ff_clone_entry, .-ff_clone_entry\n"
);

extern long ff_clone_entry(void);

static long ff_clone_call(u64 flags, void *stack, int *ptid, int *ctid, void *arg) {
    register long x0 __asm__("x0") = (long)flags;
    register void *x1 __asm__("x1") = stack;
    register int *x2 __asm__("x2") = ptid;
    register int *x3 __asm__("x3") = ctid;
    register unsigned long x4 __asm__("x4") = 0;
    register void *x5 __asm__("x5") = arg;
    __asm__ volatile("bl ff_clone_entry\n"
                     : "+r"(x0)
                     : "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5)
                     : "x8", "memory", "lr");
    return x0;
}

static void ff_futex_wait(int *addr, int val) {
    sc6(SYS_futex, (i64)addr, FUTEX_WAIT, val, 0, 0, 0);
}

static void ff_futex_wake(int *addr) {
    sc6(SYS_futex, (i64)addr, FUTEX_WAKE, 1, 0, 0, 0);
}

static void ff_mutex_init(ff_mutex *m) { m->v = 0; }

static void ff_mutex_lock(ff_mutex *m) {
    int c = 0;
    if (__atomic_compare_exchange_n(&m->v, &c, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED))
        return;
    for (;;) {
        int v = __atomic_load_n(&m->v, __ATOMIC_RELAXED);
        if (v == 0 && __atomic_compare_exchange_n(&m->v, &v, 1, 0,
                                                  __ATOMIC_ACQUIRE, __ATOMIC_RELAXED))
            return;
        ff_futex_wait(&m->v, 1);
    }
}

static void ff_mutex_unlock(ff_mutex *m) {
    __atomic_store_n(&m->v, 0, __ATOMIC_RELEASE);
    ff_futex_wake(&m->v);
}

static int ff_thread_create(ff_thread *t, void (*fn)(void *), void *arg) {
    t->stack_sz = 256U * 1024U;
    t->stack = ff_alloc(t->stack_sz);
    if (!t->stack) return -1;
    t->tid = 0;
    t->done = 0;
    t->start.fn = fn;
    t->start.arg = arg;
    t->start.done = &t->done;
    void *top = (u8 *)t->stack + t->stack_sz;
    top = (void *)((u64)top & ~15ULL);
    long r = ff_clone_call(FF_CLONE_FLAGS, top, 0, 0, &t->start);
    if (r < 0) {
        ff_free(t->stack, t->stack_sz);
        t->stack = NULL;
        return -1;
    }
    t->tid = (int)r;
    return 0;
}

static void ff_thread_join(ff_thread *t) {
    while (!__atomic_load_n(&t->done, __ATOMIC_ACQUIRE)) {
        int expected = 0;
        sc6(SYS_futex, (i64)&t->done, FUTEX_WAIT, expected, 0, 0, 0);
    }
    if (t->stack) {
        ff_free(t->stack, t->stack_sz);
        t->stack = NULL;
    }
}

#endif /* FF_POSIX */

/* ---------------- SHA-256 (for the vbmeta header hash) ---------------- */

typedef struct {
    u32 state[8];
    u64 bitlen;
    u8 buf[64];
    u32 datalen;
} sha256_ctx_t;

static const u32 SHA256_K[64] = {
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
};

static u32 be32(const u8 *p) {
    return ((u32)p[0] << 24) | ((u32)p[1] << 16) | ((u32)p[2] << 8) | (u32)p[3];
}

static u64 be64(const u8 *p) {
    return ((u64)be32(p) << 32) | (u64)be32(p + 4);
}

static u32 le32(const u8 *p) {
    return (u32)p[0] | ((u32)p[1] << 8) | ((u32)p[2] << 16) | ((u32)p[3] << 24);
}

static u16 le16(const u8 *p) {
    return (u16)((u16)p[0] | ((u16)p[1] << 8));
}

static u32 ror32(u32 x, u32 n) { return (x >> n) | (x << (32 - n)); }

static void sha256_transform(sha256_ctx_t *ctx, const u8 d[64]) {
    u32 m[64], a, b, c, dd, e, f, g, h, t1, t2;
    for (int i = 0; i < 16; i++) m[i] = be32(d + i * 4);
    for (int i = 16; i < 64; i++) {
        u32 s0 = ror32(m[i-15], 7) ^ ror32(m[i-15], 18) ^ (m[i-15] >> 3);
        u32 s1 = ror32(m[i-2], 17) ^ ror32(m[i-2], 19) ^ (m[i-2] >> 10);
        m[i] = m[i-16] + s0 + m[i-7] + s1;
    }
    a = ctx->state[0]; b = ctx->state[1]; c = ctx->state[2]; dd = ctx->state[3];
    e = ctx->state[4]; f = ctx->state[5]; g = ctx->state[6]; h = ctx->state[7];
    for (int i = 0; i < 64; i++) {
        u32 S1 = ror32(e, 6) ^ ror32(e, 11) ^ ror32(e, 25);
        u32 ch = (e & f) ^ ((~e) & g);
        t1 = h + S1 + ch + SHA256_K[i] + m[i];
        u32 S0 = ror32(a, 2) ^ ror32(a, 13) ^ ror32(a, 22);
        u32 maj = (a & b) ^ (a & c) ^ (b & c);
        t2 = S0 + maj;
        h = g; g = f; f = e; e = dd + t1; dd = c; c = b; b = a; a = t1 + t2;
    }
    ctx->state[0] += a; ctx->state[1] += b; ctx->state[2] += c; ctx->state[3] += dd;
    ctx->state[4] += e; ctx->state[5] += f; ctx->state[6] += g; ctx->state[7] += h;
}

static void sha256_init(sha256_ctx_t *ctx) {
    ctx->state[0] = 0x6a09e667; ctx->state[1] = 0xbb67ae85;
    ctx->state[2] = 0x3c6ef372; ctx->state[3] = 0xa54ff53a;
    ctx->state[4] = 0x510e527f; ctx->state[5] = 0x9b05688c;
    ctx->state[6] = 0x1f83d9ab; ctx->state[7] = 0x5be0cd19;
    ctx->bitlen = 0; ctx->datalen = 0;
}

static void sha256_update(sha256_ctx_t *ctx, const u8 *data, size_t len) {
    for (size_t i = 0; i < len; i++) {
        ctx->buf[ctx->datalen++] = data[i];
        if (ctx->datalen == 64) {
            sha256_transform(ctx, ctx->buf);
            ctx->bitlen += 512;
            ctx->datalen = 0;
        }
    }
}

static void sha256_final(sha256_ctx_t *ctx, u8 out[32]) {
    u32 i = ctx->datalen;
    ctx->buf[i++] = 0x80;
    if (i > 56) {
        while (i < 64) ctx->buf[i++] = 0;
        sha256_transform(ctx, ctx->buf);
        i = 0;
    }
    while (i < 56) ctx->buf[i++] = 0;
    ctx->bitlen += (u64)ctx->datalen * 8ULL;
    for (int j = 0; j < 8; j++) ctx->buf[63 - j] = (u8)(ctx->bitlen >> (j * 8));
    sha256_transform(ctx, ctx->buf);
    for (int j = 0; j < 8; j++) {
        out[j * 4 + 0] = (u8)(ctx->state[j] >> 24);
        out[j * 4 + 1] = (u8)(ctx->state[j] >> 16);
        out[j * 4 + 2] = (u8)(ctx->state[j] >> 8);
        out[j * 4 + 3] = (u8)(ctx->state[j]);
    }
}

/* ---------------- state ---------------- */

typedef struct {
    char file[FF_NAME_MAX];
    char name[FF_NAME_MAX];
    char part[FF_NAME_MAX];
    char dev[FF_PATH_MAX];
    u64 out_size;
    u64 done;
    u64 first_chunk_ns;
    u64 last_chunk_ns;
    u32 sparse_chunks;
    int sparse;
    int logical;
    int is_vbmeta;
    int patch_vbmeta;
    int needs_grow;
    char slot[8];
    int slot_idx;
    int src_fd;
    int dst_fd;
} job_t;

typedef struct {
    char name[FF_NAME_MAX];
    char reason[128];
} skip_t;

typedef struct {
    u32 job;
    u32 len;
    u32 fill;
    u32 pattern;
    u64 src_off;
    u64 dst_off;
} chunk_t;

static char g_root[FF_PATH_MAX];
static char g_via_file[FF_NAME_MAX];
static char g_slot[8];
static int g_slot_idx;
static int g_verbose;
static int g_allow_overlap;
static int g_workers = FF_MAX_WORKERS;
static int g_conflict;

static job_t g_jobs[FF_MAX_JOBS];
static int g_njobs;
static skip_t g_skipped[FF_MAX_SKIPPED];
static int g_nskipped;

static chunk_t *g_chunks;
static u32 g_nchunks;
static u32 g_max_chunks;
static u32 g_qnext;
static ff_mutex g_qmutex;
static u64 g_total_bytes;
static u64 g_total_done;
static int g_error;
static int g_last_pct;

/* ---------------- partition resolution ---------------- */

static int ff_try_path(const char *path, char *out, size_t outsz) {
    char full[FF_PATH_MAX];
    ff_join_path(full, sizeof(full), g_root, path);
    if (!ff_exists(full)) return 0;
    ff_copy(out, outsz, full);
    return 1;
}

static int ff_try_by_name(const char *name, char *out, size_t outsz) {
    char p[FF_PATH_MAX];
    ff_buf b;
    ff_buf_init(&b, p, sizeof(p));
    ff_buf_str(&b, "/dev/block/by-name/");
    ff_buf_str(&b, name);
    return ff_try_path(p, out, outsz);
}

static int ff_try_mapper(const char *name, char *out, size_t outsz) {
    char p[FF_PATH_MAX];
    ff_buf b;
    ff_buf_init(&b, p, sizeof(p));
    ff_buf_str(&b, "/dev/block/mapper/");
    ff_buf_str(&b, name);
    return ff_try_path(p, out, outsz);
}

static int ff_try_by_name_slot(const char *name, const char *slot, char *out, size_t outsz) {
    if (!slot || !slot[0]) return 0;
    char p[FF_PATH_MAX];
    ff_buf b;
    ff_buf_init(&b, p, sizeof(p));
    ff_buf_str(&b, "/dev/block/by-name/");
    ff_buf_str(&b, name);
    ff_buf_str(&b, slot);
    return ff_try_path(p, out, outsz);
}

static int ff_try_mapper_slot(const char *name, const char *slot, char *out, size_t outsz) {
    if (!slot || !slot[0]) return 0;
    char p[FF_PATH_MAX];
    ff_buf b;
    ff_buf_init(&b, p, sizeof(p));
    ff_buf_str(&b, "/dev/block/mapper/");
    ff_buf_str(&b, name);
    ff_buf_str(&b, slot);
    return ff_try_path(p, out, outsz);
}

/* Resolve <name> to a block device.  Exact case first, then lowercase. */
static int ff_resolve(const char *name, const char *slot, char *out, size_t outsz, int *logical) {
    char lower[FF_NAME_MAX];
    ff_lower_copy(lower, sizeof(lower), name);
    for (int pass = 0; pass < 2; pass++) {
        const char *nm = pass == 0 ? name : lower;
        if (ff_has_slot_suffix(nm)) {
            if (ff_try_by_name(nm, out, outsz)) { *logical = 0; return 1; }
            if (ff_try_mapper(nm, out, outsz)) { *logical = 1; return 1; }
        } else {
            if (ff_try_by_name_slot(nm, slot, out, outsz)) { *logical = 0; return 1; }
            if (ff_try_by_name(nm, out, outsz)) { *logical = 0; return 1; }
            if (ff_try_mapper_slot(nm, slot, out, outsz)) { *logical = 1; return 1; }
            if (ff_try_mapper(nm, out, outsz)) { *logical = 1; return 1; }
        }
    }
    return 0;
}

static int ff_dev_is_ro(const char *path) {
    int fd = ff_open_ro(path);
    if (fd < 0) return 0;
    int blk = ff_is_block(fd);
    ff_close(fd);
    if (blk) {
        char link[FF_PATH_MAX];
        if (ff_readlink(path, link, sizeof(link)) > 0) {
            const char *base = ff_basename(link);
            char ro[FF_PATH_MAX];
            ff_buf b;
            ff_buf_init(&b, ro, sizeof(ro));
            ff_buf_str(&b, g_root);
            ff_buf_str(&b, "/sys/block/");
            ff_buf_str(&b, base);
            ff_buf_str(&b, "/ro");
            char v[8];
            int n = ff_read_file(ro, v, sizeof(v) - 1);
            if (n > 0) {
                v[n] = 0;
                if (v[0] == '1') return 1;
            }
        }
    }
    int wfd = ff_open_rw(path);
    if (wfd < 0) return 1;
    ff_close(wfd);
    return 0;
}

/* ---------------- sparse images ---------------- */

static int ff_is_sparse(int fd) {
    u8 m[4];
    if (ff_pread_full(fd, m, 4, 0) < 0) return 0;
    return le32(m) == FF_SPARSE_MAGIC;
}

static int ff_sparse_size(int fd, u64 *out_size, u32 *chunks) {
    u8 h[28];
    if (ff_pread_full(fd, h, 28, 0) < 0) return -1;
    if (le32(h) != FF_SPARSE_MAGIC) return -1;
    u16 major = le16(h + 4);
    u16 fhdr_sz = le16(h + 8);
    u16 chdr_sz = le16(h + 10);
    u32 blk = le32(h + 12);
    u32 total_blks = le32(h + 16);
    u32 total_chunks = le32(h + 20);
    if (major != 1 || fhdr_sz != 28 || chdr_sz != 12) return -1;
    if (blk < 4 || (blk & 3U) != 0) return -1;
    if (total_blks > (~0ULL) / (u64)blk) return -1;
    u64 out = (u64)total_blks * (u64)blk;
    u64 ssize = ff_size(fd);
    u64 off = fhdr_sz;
    u64 dst = 0;
    for (u32 i = 0; i < total_chunks; i++) {
        if (off > ssize || ssize - off < chdr_sz) return -1;
        u8 ch[12];
        if (ff_pread_full(fd, ch, 12, off) < 0) return -1;
        u16 type = le16(ch);
        u32 chunk_sz = le32(ch + 4);
        u32 total_sz = le32(ch + 8);
        if (total_sz < chdr_sz || total_sz > ssize - off) return -1;
        if (chunk_sz > (~0ULL) / (u64)blk) return -1;
        u64 len = (u64)chunk_sz * (u64)blk;
        if (len > out - dst) return -1;
        if (type == FF_CHUNK_RAW) {
            if ((u64)(total_sz - chdr_sz) < len) return -1;
        } else if (type == FF_CHUNK_FILL || type == FF_CHUNK_CRC32) {
            if (total_sz != chdr_sz + 4U) return -1;
        } else if (type == FF_CHUNK_DONT_CARE) {
            if (total_sz != chdr_sz) return -1;
        } else {
            return -1;
        }
        dst += len;
        off += total_sz;
    }
    if (dst != out) return -1;
    *out_size = out;
    if (chunks) *chunks = total_chunks;
    return 0;
}

static int ff_add_chunks(u32 job, u64 src_off, u64 dst_off, u64 len, int fill, u32 pattern) {
    while (len > 0) {
        u32 take = len > FF_CHUNK ? FF_CHUNK : (u32)len;
        if (g_nchunks >= g_max_chunks) return -1;
        chunk_t *c = &g_chunks[g_nchunks++];
        c->job = job;
        c->len = take;
        c->fill = (u32)fill;
        c->pattern = pattern;
        c->src_off = src_off;
        c->dst_off = dst_off;
        src_off += take;
        dst_off += take;
        len -= take;
    }
    return 0;
}

static int ff_sparse_chunks(int fd, u32 job) {
    u8 h[28];
    if (ff_pread_full(fd, h, 28, 0) < 0) return -1;
    if (le32(h) != FF_SPARSE_MAGIC) return -1;
    u32 blk = le32(h + 12);
    u32 total_chunks = le32(h + 20);
    u64 off = 28;
    u64 dst = 0;
    for (u32 i = 0; i < total_chunks; i++) {
        u8 ch[12];
        if (ff_pread_full(fd, ch, 12, off) < 0) return -1;
        u16 type = le16(ch);
        u32 chunk_sz = le32(ch + 4);
        u32 total_sz = le32(ch + 8);
        u64 len = (u64)chunk_sz * (u64)blk;
        if (type == FF_CHUNK_RAW) {
            if (ff_add_chunks(job, off + 12, dst, len, 0, 0) < 0) return -1;
        } else if (type == FF_CHUNK_FILL) {
            u8 pat[4];
            if (ff_pread_full(fd, pat, 4, off + 12) < 0) return -1;
            if (ff_add_chunks(job, 0, dst, len, 1, le32(pat)) < 0) return -1;
        } else if (type == FF_CHUNK_DONT_CARE || type == FF_CHUNK_CRC32) {
            /* DONT_CARE leaves the target bytes untouched. */
        } else {
            return -1;
        }
        dst += len;
        off += total_sz;
    }
    return 0;
}

/* ---------------- scan ---------------- */

static void ff_add_skip(const char *name, const char *reason) {
    if (g_nskipped >= FF_MAX_SKIPPED) return;
    ff_copy(g_skipped[g_nskipped].name, FF_NAME_MAX, name);
    ff_copy(g_skipped[g_nskipped].reason, sizeof(g_skipped[g_nskipped].reason), reason);
    g_nskipped++;
}

static void ff_sort_names(char names[][FF_NAME_MAX], int n) {
    for (int i = 1; i < n; i++) {
        char key[FF_NAME_MAX];
        ff_copy(key, sizeof(key), names[i]);
        int j = i - 1;
        while (j >= 0 && ff_strcmp_ci(names[j], key) > 0) {
            ff_copy(names[j + 1], FF_NAME_MAX, names[j]);
            j--;
        }
        ff_copy(names[j + 1], FF_NAME_MAX, key);
    }
}

static int ff_scan(const char *folder) {
    g_njobs = 0;
    g_nskipped = 0;
    g_conflict = 0;

    static char names[FF_MAX_FILES][FF_NAME_MAX];
    int n = ff_list_dir(folder, names, FF_MAX_FILES);
    if (n < 0) {
        ff_eprint("flash_folder: cannot read folder: ");
        ff_eprint(folder);
        ff_eprint("\n");
        return 0;
    }
    ff_sort_names(names, n);

    ff_print("Folder: ");
    ff_print(folder);
    if (g_via_file[0]) {
        ff_print(" (selected via ");
        ff_print(g_via_file);
        ff_print(")");
    }
    ff_print("\nslot: ");
    ff_print(g_slot);
    ff_print("\n");

    u64 total = 0;
    for (int i = 0; i < n; i++) {
        if (!ff_ends_with_ci(names[i], ".img")) continue;

        char name[FF_NAME_MAX];
        ff_copy(name, sizeof(name), names[i]);
        name[ff_strlen(name) - 4] = 0;

        if (ff_is_excluded(name)) {
            ff_add_skip(names[i], "protected partition (userdata/metadata)");
            continue;
        }
        if (ff_is_protected_part(name)) {
            ff_add_skip(names[i], "protected partition");
            continue;
        }

        char dev[FF_PATH_MAX];
        int logical = 0;
        if (!ff_resolve(name, g_slot, dev, sizeof(dev), &logical)) {
            ff_add_skip(names[i], "no matching partition");
            continue;
        }

        char src[FF_PATH_MAX];
        ff_join_path(src, sizeof(src), folder, names[i]);
        int sfd = ff_open_ro(src);
        if (sfd < 0) {
            ff_add_skip(names[i], "cannot open image");
            continue;
        }
        u64 ssize = ff_size(sfd);
        int sparse = ff_is_sparse(sfd);
        u64 out_size = ssize;
        u32 sparse_chunks = 0;
        if (sparse && ff_sparse_size(sfd, &out_size, &sparse_chunks) < 0) {
            ff_close(sfd);
            ff_add_skip(names[i], "bad sparse image");
            continue;
        }
        ff_close(sfd);

        int tfd = ff_open_ro(dev);
        if (tfd < 0) {
            ff_add_skip(names[i], "cannot open target");
            continue;
        }
        u64 tsize = ff_size(tfd);
        int ro = ff_dev_is_ro(dev);
        ff_close(tfd);

        if (ro) {
            ff_add_skip(names[i], "target is read-only");
            continue;
        }

        int needs_grow = 0;
        if (out_size > tsize) {
            if (logical && g_root[0] == 0) {
                needs_grow = 1;
            } else {
                ff_add_skip(names[i], "target is too small");
                continue;
            }
        }

        job_t *j = &g_jobs[g_njobs];
        memset(j, 0, sizeof(*j));
        ff_copy(j->file, sizeof(j->file), src);
        ff_copy(j->name, sizeof(j->name), names[i]);
        ff_lower_copy(j->part, sizeof(j->part), name);
        ff_copy(j->dev, sizeof(j->dev), dev);
        j->out_size = out_size;
        j->sparse = sparse;
        j->sparse_chunks = sparse_chunks;
        j->logical = logical;
        j->is_vbmeta = ff_is_vbmeta(name);
        j->patch_vbmeta = j->is_vbmeta;
        j->needs_grow = needs_grow;
        ff_copy(j->slot, sizeof(j->slot), g_slot);
        j->slot_idx = g_slot_idx;
        j->src_fd = -1;
        j->dst_fd = -1;
        g_njobs++;
        total += out_size;

        ff_print("  ");
        ff_print(names[i]);
        ff_print(" -> ");
        ff_print(dev);
        ff_print(" (");
        ff_print_size(out_size);
        if (sparse) ff_print(", sparse");
        ff_print(")");
        if (j->is_vbmeta) ff_print(" [disable verification]");
        if (needs_grow) ff_print(" [will grow]");
        ff_print("\n");
    }

    int has_super = 0, has_logical = 0;
    for (int i = 0; i < g_njobs; i++) {
        if (ff_is_super(g_jobs[i].part)) has_super = 1;
        if (g_jobs[i].logical) has_logical = 1;
    }
    if (has_super && has_logical) {
        g_conflict = 1;
        ff_print("WARNING: super.img and logical partitions are both present.\n");
        ff_print("WARNING: flashing is blocked to avoid overlapping writes.\n");
    }

    for (int i = 0; i < g_nskipped; i++) {
        ff_print("SKIPPED ");
        ff_print(g_skipped[i].name);
        ff_print(" (");
        ff_print(g_skipped[i].reason);
        ff_print(")\n");
    }

    ff_print("matched: ");
    ff_print_u64((u64)g_njobs);
    ff_print(" images, ");
    ff_print_size(total);
    ff_print("\n");

    if (g_njobs == 0) {
        ff_print("scan: NO IMAGES\n");
        return 0;
    }
    if (g_conflict) {
        ff_print("scan: BLOCKED\n");
        return 0;
    }
    ff_print("scan: OK\n");
    return 1;
}

/* ---------------- logical partition grow ---------------- */

static int ff_grow_logical(const char *part, u64 need, int slot_idx) {
    if (g_root[0] != 0) return -1;
    u64 mib = (need + 1048575ULL) >> 20;
    char cmd[FF_PATH_MAX];
    ff_buf b;
    ff_buf_init(&b, cmd, sizeof(cmd));
    ff_buf_str(&b, "LP_SLOT=");
    ff_buf_u64(&b, (u64)slot_idx);
    ff_buf_str(&b, " /system/bin/lpmeta grow ");
    ff_buf_str(&b, part);
    ff_buf_str(&b, " ");
    ff_buf_u64(&b, mib);
    ff_buf_str(&b, " && { /system/bin/dmctl remove ");
    ff_buf_str(&b, part);
    ff_buf_str(&b, " 2>/dev/null || true; } && ext=$(LP_SLOT=");
    ff_buf_u64(&b, (u64)slot_idx);
    ff_buf_str(&b, " /system/bin/lpmeta dm-args ");
    ff_buf_str(&b, part);
    ff_buf_str(&b, ") && /system/bin/dmctl map ");
    ff_buf_str(&b, part);
    ff_buf_str(&b, " rw $ext");
    return ff_run_shell(cmd);
}

/* ---------------- parallel writer ---------------- */

static void ff_fill_pattern(u8 *buf, u32 pattern, u32 len) {
    if (pattern == 0) {
        memset(buf, 0, len);
        return;
    }
    u8 b0 = (u8)(pattern & 0xffU);
    u8 b1 = (u8)((pattern >> 8) & 0xffU);
    u8 b2 = (u8)((pattern >> 16) & 0xffU);
    u8 b3 = (u8)((pattern >> 24) & 0xffU);
    u32 i = 0;
    while (i + 4 <= len) {
        buf[i + 0] = b0;
        buf[i + 1] = b1;
        buf[i + 2] = b2;
        buf[i + 3] = b3;
        i += 4;
    }
    while (i < len) {
        buf[i] = (u8)((pattern >> ((i & 3U) * 8U)) & 0xffU);
        i++;
    }
}

static void ff_record_first_ns(u64 *slot, u64 ts) {
    if (ts == 0) return;
    u64 cur = __atomic_load_n(slot, __ATOMIC_RELAXED);
    while (cur == 0 || ts < cur) {
        if (__atomic_compare_exchange_n(slot, &cur, ts, 0,
                                        __ATOMIC_RELAXED, __ATOMIC_RELAXED))
            break;
    }
}

static void ff_record_last_ns(u64 *slot, u64 ts) {
    if (ts == 0) return;
    u64 cur = __atomic_load_n(slot, __ATOMIC_RELAXED);
    while (ts > cur) {
        if (__atomic_compare_exchange_n(slot, &cur, ts, 0,
                                        __ATOMIC_RELAXED, __ATOMIC_RELAXED))
            break;
    }
}

static void ff_worker(void *arg) {
    int id = (int)(long)arg;
    u8 *buf = (u8 *)ff_alloc(FF_CHUNK);
    if (!buf) {
        __atomic_store_n(&g_error, 1, __ATOMIC_RELAXED);
        return;
    }
    u64 dirty_since_sync = 0;
    for (;;) {
        if (__atomic_load_n(&g_error, __ATOMIC_RELAXED)) break;

        ff_mutex_lock(&g_qmutex);
        if (g_qnext >= g_nchunks) {
            ff_mutex_unlock(&g_qmutex);
            break;
        }
        chunk_t c = g_chunks[g_qnext++];
        ff_mutex_unlock(&g_qmutex);

        job_t *j = &g_jobs[c.job];
        u64 t_start = ff_now_ns();
        ff_record_first_ns(&j->first_chunk_ns, t_start);

        int ok;
        if (c.fill) {
            ff_fill_pattern(buf, c.pattern, c.len);
            ok = ff_pwrite_full(j->dst_fd, buf, c.len, c.dst_off) == 0;
        } else {
            ok = ff_pread_full(j->src_fd, buf, c.len, c.src_off) == 0 &&
                 ff_pwrite_full(j->dst_fd, buf, c.len, c.dst_off) == 0;
            ff_drop_cache(j->src_fd, c.src_off, c.len);
        }
        u64 t_end = ff_now_ns();
        ff_record_last_ns(&j->last_chunk_ns, t_end);
        if (!ok) {
            __atomic_store_n(&g_error, 1, __ATOMIC_RELAXED);
            break;
        }

        dirty_since_sync += c.len;
        if (dirty_since_sync >= (64ULL << 20)) {
            ff_fdatasync(j->dst_fd);
            ff_drop_cache(j->dst_fd, 0, 0);
            dirty_since_sync = 0;
        }

        __atomic_add_fetch(&j->done, c.len, __ATOMIC_RELAXED);
        u64 done = __atomic_add_fetch(&g_total_done, c.len, __ATOMIC_RELAXED);

        if (g_verbose) {
            ff_print("  chunk worker=");
            ff_print_u64((u64)id);
            ff_print(" job=");
            ff_print(g_jobs[c.job].name);
            ff_print(" off=");
            ff_print_u64(c.dst_off);
            ff_print(" len=");
            ff_print_u64(c.len);
            ff_print("\n");
        }

        if (g_total_bytes) {
            int pct = (int)((done * 100ULL) / g_total_bytes);
            int last = __atomic_load_n(&g_last_pct, __ATOMIC_RELAXED);
            if (pct > last &&
                __atomic_compare_exchange_n(&g_last_pct, &last, pct, 0,
                                            __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
                ff_print("progress=");
                ff_print_u64((u64)pct);
                ff_print("\n");
            }
        }
    }
    ff_free(buf, FF_CHUNK);
}

/* ---------------- vbmeta flags ---------------- */

static int ff_patch_vbmeta(const char *dev) {
    u64 devsz = 0;
    int fd = ff_open_ro(dev);
    if (fd < 0) return -1;
    devsz = ff_size(fd);
    if (devsz < 256) { ff_close(fd); return -1; }

    u8 hdr[256];
    if (ff_pread_full(fd, hdr, 256, 0) < 0) { ff_close(fd); return -1; }
    if (hdr[0] != 'A' || hdr[1] != 'V' || hdr[2] != 'B' || hdr[3] != '0') {
        ff_close(fd);
        return -1;
    }
    u64 auth_sz = be64(hdr + 12);
    u64 aux_sz = be64(hdr + 20);
    u32 alg = be32(hdr + 28);
    u64 hash_off = be64(hdr + 32);
    u64 hash_sz = be64(hdr + 40);
    u64 total = 256ULL + auth_sz + aux_sz;
    if (total < 256 || total > devsz || total > (1ULL << 20)) {
        ff_close(fd);
        return -1;
    }

    u8 *buf = (u8 *)ff_alloc((size_t)total);
    if (!buf) { ff_close(fd); return -1; }
    if (ff_pread_full(fd, buf, (size_t)total, 0) < 0) {
        ff_free(buf, (size_t)total);
        ff_close(fd);
        return -1;
    }
    ff_close(fd);

    u32 flags = be32(buf + 120);
    u32 new_flags = flags | 3U;
    buf[120] = (u8)((new_flags >> 24) & 0xffU);
    buf[121] = (u8)((new_flags >> 16) & 0xffU);
    buf[122] = (u8)((new_flags >> 8) & 0xffU);
    buf[123] = (u8)(new_flags & 0xffU);

    if (alg != 0 && hash_sz >= 32) {
        u64 aux_off = 256ULL + auth_sz;
        sha256_ctx_t sha;
        sha256_init(&sha);
        sha256_update(&sha, buf, 256);
        sha256_update(&sha, buf + aux_off, (size_t)aux_sz);
        u8 digest[32];
        sha256_final(&sha, digest);
        u64 hash_abs = 256ULL + hash_off;
        if (hash_abs + 32 <= total) memcpy(buf + hash_abs, digest, 32);
    }

    int wfd = ff_open_rw(dev);
    if (wfd < 0) {
        ff_free(buf, (size_t)total);
        return -1;
    }
    int rc = ff_pwrite_full(wfd, buf, (size_t)total, 0) == 0 ? 0 : -1;
    ff_fsync(wfd);
    ff_close(wfd);
    ff_free(buf, (size_t)total);

    if (rc == 0) {
        int rfd = ff_open_ro(dev);
        if (rfd >= 0) {
            u8 chk[4];
            if (ff_pread_full(rfd, chk, 4, 120) == 0 && be32(chk) != new_flags) rc = -1;
            ff_close(rfd);
        }
    }
    return rc;
}

/* ---------------- flash ---------------- */

static void ff_cleanup_run(void) {
    for (int i = 0; i < g_njobs; i++) {
        job_t *j = &g_jobs[i];
        if (j->dst_fd >= 0) {
            ff_fdatasync(j->dst_fd);
            ff_drop_cache(j->dst_fd, 0, 0);
            ff_close(j->dst_fd);
            j->dst_fd = -1;
        }
        if (j->src_fd >= 0) {
            ff_drop_cache(j->src_fd, 0, 0);
            ff_close(j->src_fd);
            j->src_fd = -1;
        }
    }
    if (g_chunks) {
        ff_free(g_chunks, (size_t)g_max_chunks * sizeof(chunk_t));
        g_chunks = NULL;
    }
}

static int ff_run_jobs(void) {
    if (g_njobs == 0) return 1;
    if (g_conflict && !g_allow_overlap) {
        ff_eprint("flash_folder: blocked: super.img and logical partitions overlap\n");
        return 1;
    }

    u64 t0 = ff_now_ms();

    /* Open every source and target before writing a single byte. */
    for (int i = 0; i < g_njobs; i++) {
        job_t *j = &g_jobs[i];
        j->src_fd = ff_open_ro(j->file);
        if (j->src_fd < 0) {
            ff_eprint("flash_folder: cannot open ");
            ff_eprint(j->file);
            ff_eprint("\n");
            ff_cleanup_run();
            return 1;
        }
        if (j->needs_grow) {
            ff_print("  grow ");
            ff_print(j->part);
            ff_print(" to ");
            ff_print_size(j->out_size);
            ff_print("\n");
            if (ff_grow_logical(j->part, j->out_size, j->slot_idx) != 0) {
                ff_eprint("flash_folder: cannot grow ");
                ff_eprint(j->part);
                ff_eprint("\n");
                ff_cleanup_run();
                return 1;
            }
        }
        j->dst_fd = ff_open_rw(j->dev);
        if (j->dst_fd < 0) {
            ff_eprint("flash_folder: cannot open target ");
            ff_eprint(j->dev);
            ff_eprint("\n");
            ff_cleanup_run();
            return 1;
        }
        u64 tsize = ff_size(j->dst_fd);
        if (j->out_size > tsize) {
            ff_eprint("flash_folder: target too small: ");
            ff_eprint(j->dev);
            ff_eprint("\n");
            ff_cleanup_run();
            return 1;
        }
    }

    /* Slice every image into 4 MiB chunks in one shared queue. */
    g_max_chunks = 0;
    for (int i = 0; i < g_njobs; i++) {
        g_max_chunks += (u32)((g_jobs[i].out_size + FF_CHUNK - 1) / FF_CHUNK) + 1;
        if (g_jobs[i].sparse) g_max_chunks += g_jobs[i].sparse_chunks;
    }
    g_chunks = (chunk_t *)ff_alloc((size_t)g_max_chunks * sizeof(chunk_t));
    if (!g_chunks) {
        ff_eprint("flash_folder: out of memory for the chunk queue\n");
        ff_cleanup_run();
        return 1;
    }
    g_nchunks = 0;
    g_total_bytes = 0;
    for (int i = 0; i < g_njobs; i++) {
        job_t *j = &g_jobs[i];
        if (j->sparse) {
            if (ff_sparse_chunks(j->src_fd, (u32)i) < 0) {
                ff_eprint("flash_folder: bad sparse image: ");
                ff_eprint(j->name);
                ff_eprint("\n");
                ff_cleanup_run();
                return 1;
            }
        } else {
            if (ff_add_chunks((u32)i, 0, 0, j->out_size, 0, 0) < 0) {
                ff_eprint("flash_folder: chunk queue overflow\n");
                ff_cleanup_run();
                return 1;
            }
        }
        g_total_bytes += j->out_size;
    }

    int workers = g_workers;
    if (workers > FF_MAX_WORKERS) workers = FF_MAX_WORKERS;
    if (workers < 1) workers = 1;
    if ((u32)workers > g_nchunks) workers = (int)g_nchunks;

    ff_print("flash: ");
    ff_print_u64((u64)g_njobs);
    ff_print(" images, ");
    ff_print_size(g_total_bytes);
    ff_print(", ");
    ff_print_u64((u64)workers);
    ff_print(" workers, ");
    ff_print_u64((u64)g_nchunks);
    ff_print(" chunks\n");

    g_qnext = 0;
    g_total_done = 0;
    g_error = 0;
    g_last_pct = 0;
    ff_mutex_init(&g_qmutex);

    ff_thread threads[FF_MAX_WORKERS];
    int spawned = 0;
    for (int w = 0; w < workers; w++) {
        if (ff_thread_create(&threads[w], ff_worker, (void *)(long)w) != 0) {
            ff_eprint("flash_folder: cannot start worker\n");
            __atomic_store_n(&g_error, 1, __ATOMIC_RELAXED);
            break;
        }
        spawned++;
    }
    for (int w = 0; w < spawned; w++) ff_thread_join(&threads[w]);

    for (int i = 0; i < g_njobs; i++) {
        job_t *j = &g_jobs[i];
        if (j->dst_fd >= 0) {
            ff_fdatasync(j->dst_fd);
            ff_drop_cache(j->dst_fd, 0, 0);
            ff_close(j->dst_fd);
            j->dst_fd = -1;
        }
        if (j->src_fd >= 0) {
            ff_drop_cache(j->src_fd, 0, 0);
            ff_close(j->src_fd);
            j->src_fd = -1;
        }
    }

    int rc = __atomic_load_n(&g_error, __ATOMIC_RELAXED) ? 1 : 0;

    for (int i = 0; i < g_njobs; i++) {
        job_t *j = &g_jobs[i];
        if (j->is_vbmeta || j->patch_vbmeta) {
            ff_print("  disable-verify ");
            ff_print(j->name);
            ff_print(": ");
            if (ff_patch_vbmeta(j->dev) == 0) {
                ff_print("flags=3\n");
            } else {
                ff_print("FAILED\n");
                rc = 1;
            }
        }
    }

    u64 elapsed = ff_now_ms() - t0;
    for (int i = 0; i < g_njobs; i++) {
        job_t *j = &g_jobs[i];
        u64 jms = 0;
        if (j->last_chunk_ns > j->first_chunk_ns) {
            jms = (j->last_chunk_ns - j->first_chunk_ns) / 1000000ULL;
        }
        if (j->done > 0 && jms == 0) jms = 1;
        ff_print("  ");
        ff_print(j->name);
        ff_print(": ");
        ff_print_size(j->done);
        ff_print(" in ");
        ff_print_secs(jms);
        ff_print(" (");
        ff_print_speed(j->done, jms);
        ff_print(")\n");
    }
    ff_print("done: ");
    ff_print_u64((u64)g_njobs);
    ff_print(" images, ");
    ff_print_size(g_total_done);
    ff_print(" in ");
    ff_print_secs(elapsed);
    ff_print(" (");
    ff_print_speed(g_total_done, elapsed);
    ff_print(")\n");

    ff_free(g_chunks, (size_t)g_max_chunks * sizeof(chunk_t));
    g_chunks = NULL;
    return rc;
}

static int ff_flash(const char *folder) {
    if (!ff_scan(folder)) return 1;
    return ff_run_jobs();
}

/* ---------------- explicit batch manifest ----------------
 * Each line: <part>\t<slot a|b|all>\t<flags>\t<image path>\n
 * Consecutive fastboot flash commands from a script become one batch so
 * they still run through the 8-worker chunk queue. */

static void ff_trim(char *s) {
    size_t n = ff_strlen(s);
    while (n && (s[n - 1] == ' ' || s[n - 1] == '\t' || s[n - 1] == '\r' || s[n - 1] == '\n')) s[--n] = 0;
    size_t i = 0;
    while (s[i] == ' ' || s[i] == '\t') i++;
    if (i) memmove(s, s + i, n - i + 1);
}

static int ff_split_tabs(char *line, char *out[], int max) {
    int n = 0;
    out[n++] = line;
    for (char *p = line; *p; p++) {
        if (*p == '\t') {
            *p = 0;
            if (n >= max) return n;
            out[n++] = p + 1;
        }
    }
    return n;
}

static int ff_load_batch(const char *manifest) {
    g_njobs = 0;
    g_nskipped = 0;
    g_conflict = 0;

    char *buf = (char *)ff_alloc(1U << 20);
    if (!buf) {
        ff_eprint("flash_folder: out of memory for batch manifest\n");
        return 0;
    }
    int n = ff_read_file(manifest, buf, (1U << 20) - 1);
    if (n < 0) {
        ff_eprint("flash_folder: cannot read batch manifest: ");
        ff_eprint(manifest);
        ff_eprint("\n");
        ff_free(buf, 1U << 20);
        return 0;
    }
    buf[n] = 0;

    ff_print("Batch: ");
    ff_print(manifest);
    ff_print("\nslot: ");
    ff_print(g_slot);
    ff_print("\n");

    u64 total = 0;
    char *p = buf;
    while (*p) {
        char *line = p;
        while (*p && *p != '\n') p++;
        if (*p) *p++ = 0;
        size_t ll = ff_strlen(line);
        if (ll && line[ll - 1] == '\r') line[ll - 1] = 0;
        if (!line[0] || line[0] == '#') continue;
        char *f[4] = {0, 0, 0, 0};
        if (ff_split_tabs(line, f, 4) < 4) {
            ff_add_skip(line, "bad manifest line");
            continue;
        }
        char *part = f[0];
        char *slotf = f[1];
        char *flags = f[2];
        char *path = f[3];
        ff_trim(part);
        ff_trim(slotf);
        ff_trim(flags);
        ff_trim(path);
        if (!part[0] || !path[0]) continue;

        if (ff_is_protected_part(part)) {
            ff_add_skip(part, "protected partition");
            continue;
        }

        int has_suf = ff_has_slot_suffix(part);
        char tslots[2][8];
        int nt = 0;
        if (ff_strcmp(slotf, "all") == 0 && !has_suf) {
            ff_copy(tslots[0], sizeof(tslots[0]), "_a");
            ff_copy(tslots[1], sizeof(tslots[1]), "_b");
            nt = 2;
        } else {
            if (ff_strcmp(slotf, "a") == 0 || ff_strcmp(slotf, "_a") == 0)
                ff_copy(tslots[0], sizeof(tslots[0]), "_a");
            else if (ff_strcmp(slotf, "b") == 0 || ff_strcmp(slotf, "_b") == 0)
                ff_copy(tslots[0], sizeof(tslots[0]), "_b");
            else
                ff_copy(tslots[0], sizeof(tslots[0]), g_slot);
            nt = 1;
        }

        char base[FF_NAME_MAX];
        ff_base_name(base, sizeof(base), part);
        ff_lower_copy(base, sizeof(base), base);
        int patch = ff_is_vbmeta(part) ||
                    ff_contains_ci(flags, "disable-verit") ||
                    ff_contains_ci(flags, "patch-vbmeta");

        for (int t = 0; t < nt; t++) {
            if (g_njobs >= FF_MAX_JOBS) {
                ff_add_skip(part, "too many images in batch");
                break;
            }
            const char *tslot = tslots[t];
            char dev[FF_PATH_MAX];
            int logical = 0;
            if (!ff_resolve(part, tslot, dev, sizeof(dev), &logical)) {
                ff_add_skip(part, "no matching partition");
                continue;
            }
            int sfd = ff_open_ro(path);
            if (sfd < 0) {
                ff_add_skip(part, "cannot open image");
                continue;
            }
            u64 ssize = ff_size(sfd);
            int sparse = ff_is_sparse(sfd);
            u64 out_size = ssize;
            u32 schunks = 0;
            if (sparse && ff_sparse_size(sfd, &out_size, &schunks) < 0) {
                ff_close(sfd);
                ff_add_skip(part, "bad sparse image");
                continue;
            }
            ff_close(sfd);
            int tfd = ff_open_ro(dev);
            if (tfd < 0) {
                ff_add_skip(part, "cannot open target");
                continue;
            }
            u64 tsize = ff_size(tfd);
            int ro = ff_dev_is_ro(dev);
            ff_close(tfd);
            if (ro) {
                ff_add_skip(part, "target is read-only");
                continue;
            }
            int needs_grow = 0;
            if (out_size > tsize) {
                if (logical && g_root[0] == 0) needs_grow = 1;
                else {
                    ff_add_skip(part, "target is too small");
                    continue;
                }
            }
            job_t *j = &g_jobs[g_njobs];
            memset(j, 0, sizeof(*j));
            ff_copy(j->file, sizeof(j->file), path);
            const char *bn = ff_basename(path);
            ff_copy(j->name, sizeof(j->name), bn[0] ? bn : part);
            ff_copy(j->part, sizeof(j->part), base);
            ff_copy(j->dev, sizeof(j->dev), dev);
            j->out_size = out_size;
            j->sparse = sparse;
            j->sparse_chunks = schunks;
            j->logical = logical;
            j->is_vbmeta = ff_is_vbmeta(part);
            j->patch_vbmeta = patch;
            j->needs_grow = needs_grow;
            ff_copy(j->slot, sizeof(j->slot), tslot);
            j->slot_idx = (tslot[1] == 'b') ? 1 : 0;
            j->src_fd = -1;
            j->dst_fd = -1;
            g_njobs++;
            total += out_size;

            ff_print("  ");
            ff_print(part);
            if (!has_suf) ff_print(tslot);
            ff_print(" -> ");
            ff_print(dev);
            ff_print(" (");
            ff_print_size(out_size);
            if (sparse) ff_print(", sparse");
            ff_print(")");
            if (j->patch_vbmeta) ff_print(" [disable verification]");
            if (needs_grow) ff_print(" [will grow]");
            ff_print("\n");
        }
    }

    int has_super = 0, has_logical = 0;
    for (int i = 0; i < g_njobs; i++) {
        if (ff_is_super(g_jobs[i].part)) has_super = 1;
        if (g_jobs[i].logical) has_logical = 1;
    }
    if (has_super && has_logical) {
        g_conflict = 1;
        ff_print("WARNING: super.img and logical partitions are both present.\n");
        ff_print("WARNING: flashing is blocked to avoid overlapping writes.\n");
    }
    for (int i = 0; i < g_nskipped; i++) {
        ff_print("SKIPPED ");
        ff_print(g_skipped[i].name);
        ff_print(" (");
        ff_print(g_skipped[i].reason);
        ff_print(")\n");
    }
    ff_print("matched: ");
    ff_print_u64((u64)g_njobs);
    ff_print(" images, ");
    ff_print_size(total);
    ff_print("\n");
    ff_free(buf, 1U << 20);
    if (g_njobs == 0) {
        ff_print("batch: NO IMAGES\n");
        return 0;
    }
    if (g_conflict) {
        ff_print("batch: BLOCKED\n");
        return 0;
    }
    ff_print("batch: OK\n");
    return 1;
}

/* ---------------- free space check ---------------- */

static int ff_parse_u64(const char *s, u64 *out) {
    u64 v = 0;
    if (!s || !*s) return 0;
    for (; *s; s++) {
        if (*s < '0' || *s > '9') return 0;
        v = v * 10ULL + (u64)(*s - '0');
    }
    *out = v;
    return 1;
}

static int ff_cmd_space(const char *dir, const char *need_str) {
    u64 need = 0;
    if (!ff_parse_u64(need_str, &need)) {
        ff_eprint("flash_folder: space: bad byte count\n");
        return 1;
    }
    u64 freeb = 0;
#ifdef FF_POSIX
    struct statvfs st;
    if (statvfs(dir, &st) != 0) {
        ff_eprint("flash_folder: cannot statvfs ");
        ff_eprint(dir);
        ff_eprint("\n");
        return 1;
    }
    freeb = (u64)st.f_bavail * (u64)st.f_frsize;
#else
    union { u64 a[32]; u8 b[256]; } st;
    memset(&st, 0, sizeof(st));
    if (sc6(SYS_statfs, (i64)dir, (i64)&st, 0, 0, 0, 0) != 0) {
        ff_eprint("flash_folder: cannot statvfs ");
        ff_eprint(dir);
        ff_eprint("\n");
        return 1;
    }
    u64 bsize = st.a[1];
    u64 bavail = st.a[4];
    freeb = bsize * bavail;
#endif
    ff_print("space: free=");
    ff_print_u64(freeb);
    ff_print(" need=");
    ff_print_u64(need);
    ff_print("\n");
    if (freeb < need) {
        ff_eprint("space: INSUFFICIENT\n");
        return 1;
    }
    ff_print("space: OK\n");
    return 0;
}

/* ---------------- main ---------------- */

static void ff_detect_slot(void) {
    char cmd[8192];
    int n = ff_read_file("/proc/cmdline", cmd, sizeof(cmd) - 1);
    if (n > 0) {
        cmd[n] = 0;
        const char *key = "androidboot.slot_suffix=";
        size_t kl = ff_strlen(key);
        for (int i = 0; i + (int)kl + 2 < n; i++) {
            if (ff_strncmp(cmd + i, key, kl) == 0) {
                g_slot[0] = cmd[i + (int)kl];
                g_slot[1] = cmd[i + (int)kl + 1];
                g_slot[2] = 0;
                return;
            }
        }
    }
    ff_copy(g_slot, sizeof(g_slot), "_a");
}

/* Accept a folder or any file inside it.  A regular file resolves to its
 * parent directory, so tapping boot.img flashes the whole folder. */
static int ff_resolve_folder(const char *input, char *folder, size_t cap) {
    u32 mode = ff_path_mode(input);
    if ((mode & FF_S_IFMT) == FF_S_IFDIR) {
        ff_copy(folder, cap, input);
        g_via_file[0] = 0;
        return 0;
    }
    if ((mode & FF_S_IFMT) != FF_S_IFREG) return -1;

    ff_copy(folder, cap, input);
    size_t n = ff_strlen(folder);
    while (n > 1 && folder[n - 1] == '/') folder[--n] = 0;
    char *slash = NULL;
    for (size_t i = 0; i < n; i++)
        if (folder[i] == '/') slash = folder + i;
    if (!slash) {
        ff_copy(g_via_file, sizeof(g_via_file), folder);
        ff_copy(folder, cap, ".");
    } else if (slash == folder) {
        ff_copy(g_via_file, sizeof(g_via_file), slash + 1);
        folder[1] = 0;
    } else {
        ff_copy(g_via_file, sizeof(g_via_file), slash + 1);
        *slash = 0;
    }
    return 1;
}

static int ff_parse_int(const char *s) {
    int v = 0;
    while (*s >= '0' && *s <= '9') { v = v * 10 + (*s - '0'); s++; }
    return v;
}

static void ff_usage(void) {
    ff_eprint("Usage: flash_folder scan  [--root DIR] [--slot _a|_b] [--verbose] <folder>\n");
    ff_eprint("       flash_folder flash [--root DIR] [--slot _a|_b] [--jobs N] [--verbose]\n");
    ff_eprint("                           [--allow-overlap] <folder>\n");
    ff_eprint("       flash_folder batch [...same options...] <manifest>\n");
    ff_eprint("       flash_folder space <dir> <needed-bytes>\n");
    ff_eprint("       flash_folder --version\n");
}

int main(int argc, char **argv) {
    if (argc < 2) { ff_usage(); return 1; }
    if (ff_strcmp(argv[1], "--version") == 0 || ff_strcmp(argv[1], "-V") == 0) {
        ff_print(FF_VERSION "\n");
        return 0;
    }

    const char *cmd = argv[1];
    if (ff_strcmp(cmd, "space") == 0) {
        if (argc < 4) { ff_usage(); return 1; }
        return ff_cmd_space(argv[2], argv[3]);
    }
    const char *folder = NULL;
    g_root[0] = 0;
    g_slot[0] = 0;

    for (int i = 2; i < argc; i++) {
        const char *a = argv[i];
        if (ff_strcmp(a, "--root") == 0 && i + 1 < argc) {
            ff_copy(g_root, sizeof(g_root), argv[++i]);
        } else if (ff_strcmp(a, "--slot") == 0 && i + 1 < argc) {
            ff_copy(g_slot, sizeof(g_slot), argv[++i]);
        } else if (ff_strcmp(a, "--jobs") == 0 && i + 1 < argc) {
            g_workers = ff_parse_int(argv[++i]);
        } else if (ff_strcmp(a, "--verbose") == 0) {
            g_verbose = 1;
        } else if (ff_strcmp(a, "--allow-overlap") == 0) {
            g_allow_overlap = 1;
        } else if (a[0] == '-') {
            ff_eprint("flash_folder: unknown option: ");
            ff_eprint(a);
            ff_eprint("\n");
            return 1;
        } else {
            folder = a;
        }
    }

    if (!folder) { ff_usage(); return 1; }
    if (!g_slot[0]) ff_detect_slot();
    g_slot_idx = (g_slot[1] == 'b') ? 1 : 0;

    if (ff_strcmp(cmd, "batch") == 0) {
        if (!ff_load_batch(folder)) return 1;
        return ff_run_jobs();
    }

    char resolved[FF_PATH_MAX];
    if (ff_resolve_folder(folder, resolved, sizeof(resolved)) < 0) {
        ff_eprint("flash_folder: no such folder or file: ");
        ff_eprint(folder);
        ff_eprint("\n");
        return 1;
    }
    folder = resolved;

    if (ff_strcmp(cmd, "scan") == 0) return ff_scan(folder) ? 0 : 1;
    if (ff_strcmp(cmd, "flash") == 0) return ff_flash(folder);

    ff_usage();
    return 1;
}

#ifndef FF_POSIX
__attribute__((naked)) void _start(void) {
    __asm__ volatile(
        "ldr x0, [sp]\n"
        "add x1, sp, #8\n"
        "and sp, x1, #-16\n"
        "bl main\n"
        "mov x8, #93\n"
        "svc #0\n"
    );
}
#endif
