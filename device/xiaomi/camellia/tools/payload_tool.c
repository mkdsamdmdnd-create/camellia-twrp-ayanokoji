/*
 * payload_tool.c - Freestanding static AArch64 OTA payload.bin inspector & single-partition extractor.
 *
 * Usage:
 *   payload_tool list <payload.bin> [base_offset]
 *   payload_tool info <payload.bin> [base_offset]
 *   payload_tool check <payload.bin> [base_offset]
 *   payload_tool --version
 *   payload_tool extract [-j N] <payload.bin> <partition> <out.img|blockdev> [base_offset]
 *   payload_tool zipbase <archive.zip> [entry]
 *
 * extract runs up to 8 worker processes (clone(SIGCHLD) == fork) over
 * independent full-OTA operations.  Every worker reads with pread64 and
 * writes with pwrite64, so no worker changes a shared file offset and no
 * decompressor state is shared.  Default is 4 workers; -j 1 is serial.
 * Ops run in parallel only when ALL of them are full-OTA ops (REPLACE,
 * REPLACE_BZ, REPLACE_XZ, ZERO, DISCARD) with no source/delta fields.
 *
 * base_offset lets the payload live inside a ZIP (stored, uncompressed), so no
 * 2 GiB copy to disk is needed.  When <out> is a /dev/block/ node the extents
 * are written straight into the partition (no intermediate image, no dd).
 *
 * Supports CrAU v2 manifests and InstallOperation types:
 *   0 = REPLACE (raw)
 *   1 = REPLACE_BZ (bzip2)
 *   6 = ZERO
 *   8 = REPLACE_XZ (.xz / LZMA2 + optional CRC32/CRC64/SHA256 block check)
 * Verifies per-op data_sha256_hash and final new_partition_info.hash when present.
 */

#include <stdint.h>
#include <stddef.h>
#ifdef __ANDROID_BUILD__
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif
#include <errno.h>
#include <fcntl.h>
#include <sched.h>
#include <signal.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#endif

/* ---------------- Syscall / freestanding primitives ---------------- */

#define SYS_ftruncate  46
#define SYS_openat     56
#define SYS_close      57
#define SYS_lseek      62
#define SYS_read       63
#define SYS_write      64
#define SYS_pread64    67
#define SYS_pwrite64   68
#define SYS_fdatasync  83
#define SYS_exit       93
#define SYS_exit_group 94
#define SYS_munmap     215
#define SYS_clone      220
#define SYS_mmap       222
#define SYS_fadvise64     223
#define SYS_wait4         260
#define SYS_clock_gettime 113
#define SYS_sched_yield   124
#define SYS_rt_sigaction  134

#define SIGCHLD 17
#define DEFAULT_JOBS 4
#define MAX_JOBS 8

#ifndef __ANDROID_BUILD__
#define AT_FDCWD   (-100)
#define O_RDONLY   0
#define O_RDWR     2
#define O_CREAT    0100
#define O_TRUNC    01000
#define SEEK_SET   0
#define SEEK_END   2

#define PROT_READ     1
#define PROT_WRITE    2
#define MAP_SHARED    1
#define MAP_PRIVATE   2
#define MAP_ANONYMOUS 0x20
#endif

#ifndef __ANDROID_BUILD__
static inline int64_t sc6(int64_t n, int64_t a0, int64_t a1, int64_t a2,
                          int64_t a3, int64_t a4, int64_t a5) {
    register int64_t x8 __asm__("x8") = n;
    register int64_t x0 __asm__("x0") = a0;
    register int64_t x1 __asm__("x1") = a1;
    register int64_t x2 __asm__("x2") = a2;
    register int64_t x3 __asm__("x3") = a3;
    register int64_t x4 __asm__("x4") = a4;
    register int64_t x5 __asm__("x5") = a5;
    __asm__ volatile("svc #0"
                     : "+r"(x0)
                     : "r"(x8), "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5)
                     : "memory");
    return x0;
}
#else
static inline int64_t sc6(int64_t n, int64_t a0, int64_t a1, int64_t a2,
                          int64_t a3, int64_t a4, int64_t a5) {
    long r = syscall(n, a0, a1, a2, a3, a4, a5);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
}
#endif

static inline int sys_open(const char *p, int fl, int mode) {
#ifdef __ANDROID_BUILD__
    int r = open(p, fl, mode);
    return r < 0 ? -errno : r;
#else
    return (int)sc6(SYS_openat, AT_FDCWD, (int64_t)p, fl, mode, 0, 0);
#endif
}
static inline int sys_close(int fd) {
#ifdef __ANDROID_BUILD__
    int r = close(fd);
    return r < 0 ? -errno : r;
#else
    return (int)sc6(SYS_close, fd, 0, 0, 0, 0, 0);
#endif
}
static inline int64_t sys_lseek(int fd, int64_t off, int wh) {
#ifdef __ANDROID_BUILD__
    off_t r = lseek(fd, (off_t)off, wh);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
#else
    return sc6(SYS_lseek, fd, off, wh, 0, 0, 0);
#endif
}
static inline int64_t sys_read(int fd, void *buf, size_t n) {
#ifdef __ANDROID_BUILD__
    ssize_t r = read(fd, buf, n);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
#else
    return sc6(SYS_read, fd, (int64_t)buf, (int64_t)n, 0, 0, 0);
#endif
}
static inline int64_t sys_write(int fd, const void *buf, size_t n) {
#ifdef __ANDROID_BUILD__
    ssize_t r = write(fd, buf, n);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
#else
    return sc6(SYS_write, fd, (int64_t)buf, (int64_t)n, 0, 0, 0);
#endif
}
static inline int sys_ftruncate(int fd, int64_t sz) {
#ifdef __ANDROID_BUILD__
    int r = ftruncate(fd, (off_t)sz);
    return r < 0 ? -errno : r;
#else
    return (int)sc6(SYS_ftruncate, fd, sz, 0, 0, 0, 0);
#endif
}
static inline int sys_fdatasync(int fd) {
#ifdef __ANDROID_BUILD__
    int r;
    do { r = fdatasync(fd); } while (r < 0 && errno == EINTR);
    return r < 0 ? -errno : r;
#else
    int64_t r;
    do { r = sc6(SYS_fdatasync, fd, 0, 0, 0, 0, 0); } while (r == -4);
    return (int)r;
#endif
}
static inline void sys_fadvise_dontneed(int fd, uint64_t off, uint64_t len) {
#ifdef __ANDROID_BUILD__
#ifdef POSIX_FADV_DONTNEED
    (void)posix_fadvise(fd, (off_t)off, (off_t)len, POSIX_FADV_DONTNEED);
#else
    (void)fd; (void)off; (void)len;
#endif
#else
    (void)sc6(SYS_fadvise64, fd, (int64_t)off, (int64_t)len, 4, 0, 0);
#endif
}
static inline int64_t sys_pread(int fd, void *buf, size_t n, uint64_t off) {
#ifdef __ANDROID_BUILD__
    long r = (long)pread(fd, buf, n, (off_t)off);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
#else
    return sc6(SYS_pread64, fd, (int64_t)buf, (int64_t)n, (int64_t)off, 0, 0);
#endif
}
static inline int64_t sys_pwrite(int fd, const void *buf, size_t n, uint64_t off) {
#ifdef __ANDROID_BUILD__
    long r = (long)pwrite(fd, buf, n, (off_t)off);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
#else
    return sc6(SYS_pwrite64, fd, (int64_t)buf, (int64_t)n, (int64_t)off, 0, 0);
#endif
}
/* clone(SIGCHLD, NULL) is fork(): isolated address space, own decoder state. */
static inline int64_t sys_clone(uint64_t flags, void *stack) {
#ifdef __ANDROID_BUILD__
    (void)flags;
    (void)stack;
    long p = (long)fork();
    return p < 0 ? (int64_t)(-errno) : (int64_t)p;
#else
    return sc6(SYS_clone, (int64_t)flags, (int64_t)stack, 0, 0, 0, 0);
#endif
}
static inline int64_t sys_wait4(int64_t pid, int *status, int opts) {
#ifdef __ANDROID_BUILD__
    long r = (long)waitpid((int)pid, status, opts);
    return r < 0 ? (int64_t)(-errno) : (int64_t)r;
#else
    return sc6(SYS_wait4, pid, (int64_t)status, opts, 0, 0, 0);
#endif
}
__attribute__((noreturn)) static inline void sys_exit_group(int code) {
#ifdef __ANDROID_BUILD__
    _exit(code);
#else
    sc6(SYS_exit_group, code, 0, 0, 0, 0, 0);
    __builtin_unreachable();
#endif
}
static inline void *sys_mmap(size_t len) {
#ifdef __ANDROID_BUILD__
    void *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    return p == MAP_FAILED ? NULL : p;
#else
    int64_t r = sc6(SYS_mmap, 0, (int64_t)len, PROT_READ | PROT_WRITE,
                    MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (r < 0 && r >= -4095) return NULL;
    return (void *)r;
#endif
}
static inline void *sys_mmap_shared(size_t len) {
#ifdef __ANDROID_BUILD__
    void *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    return p == MAP_FAILED ? NULL : p;
#else
    int64_t r = sc6(SYS_mmap, 0, (int64_t)len, PROT_READ | PROT_WRITE,
                    MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (r < 0 && r >= -4095) return NULL;
    return (void *)r;
#endif
}
static inline void sys_sched_yield(void) {
#ifdef __ANDROID_BUILD__
    sched_yield();
#else
    sc6(SYS_sched_yield, 0, 0, 0, 0, 0, 0);
#endif
}
static void sys_ignore_sigpipe(void) {
#ifdef __ANDROID_BUILD__
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = SIG_IGN;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGPIPE, &sa, NULL);
#else
    struct {
        uint64_t handler;
        uint64_t flags;
        uint64_t restorer;
        uint64_t mask;
    } ksa;
    ksa.handler = 1ULL; /* SIG_IGN */
    ksa.flags = 0;
    ksa.restorer = 0;
    ksa.mask = 0;
    sc6(SYS_rt_sigaction, 13 /* SIGPIPE */, (int64_t)&ksa, 0, 8, 0, 0);
#endif
}
static inline void sys_munmap(void *p, size_t len) {
#ifdef __ANDROID_BUILD__
    if (p && len) munmap(p, len);
#else
    if (p && len) sc6(SYS_munmap, (int64_t)p, (int64_t)len, 0, 0, 0, 0);
#endif
}
__attribute__((noreturn)) static inline void sys_exit(int code) {
#ifdef __ANDROID_BUILD__
    _exit(code);
#else
    sc6(SYS_exit, code, 0, 0, 0, 0, 0);
    __builtin_unreachable();
#endif
}

#ifndef __ANDROID_BUILD__
void *memset(void *dst, int v, size_t n) {
    volatile uint8_t *d = (volatile uint8_t *)dst;
    uint8_t c = (uint8_t)v;
    for (size_t i = 0; i < n; i++) d[i] = c;
    return dst;
}

void *memcpy(void *dst, const void *src, size_t n) {
    volatile uint8_t *d = (volatile uint8_t *)dst;
    const volatile uint8_t *s = (const volatile uint8_t *)src;
    for (size_t i = 0; i < n; i++) d[i] = s[i];
    return dst;
}

void *memmove(void *dst, const void *src, size_t n) {
    volatile uint8_t *d = (volatile uint8_t *)dst;
    const volatile uint8_t *s = (const volatile uint8_t *)src;
    if (d < s) {
        for (size_t i = 0; i < n; i++) d[i] = s[i];
    } else if (d > s) {
        for (size_t i = n; i > 0; i--) d[i - 1] = s[i - 1];
    }
    return dst;
}

int memcmp(const void *a, const void *b, size_t n) {
    const uint8_t *p = (const uint8_t *)a, *q = (const uint8_t *)b;
    for (size_t i = 0; i < n; i++) {
        if (p[i] != q[i]) return (int)p[i] - (int)q[i];
    }
    return 0;
}
#endif

static size_t xstrlen(const char *s) {
    size_t n = 0;
    while (s[n]) n++;
    return n;
}

static int xstrcmp(const char *a, const char *b) {
    while (*a && *a == *b) { a++; b++; }
    return (int)(uint8_t)*a - (int)(uint8_t)*b;
}

static int64_t xwrite_fd(int fd, const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t off = 0;
    while (off < n) {
        int64_t w = sys_write(fd, p + off, n - off);
        if (w == -4) continue;
        if (w <= 0) return -1;
        off += (size_t)w;
    }
    return (int64_t)off;
}

static int64_t xread_fd(int fd, void *buf, size_t n) {
    uint8_t *p = (uint8_t *)buf;
    size_t off = 0;
    while (off < n) {
        int64_t r = sys_read(fd, p + off, n - off);
        if (r == -4) continue;
        if (r < 0) return -1;
        if (r == 0) break;
        off += (size_t)r;
    }
    return (int64_t)off;
}

/* Offset-explicit I/O: safe when several processes share one open file. */
static int64_t xpread_fd(int fd, void *buf, size_t n, uint64_t off) {
    uint8_t *p = (uint8_t *)buf;
    size_t got = 0;
    while (got < n) {
        int64_t r = sys_pread(fd, p + got, n - got, off + (uint64_t)got);
        if (r == -4) continue;
        if (r < 0) return -1;
        if (r == 0) break;
        got += (size_t)r;
    }
    return (int64_t)got;
}

static int64_t xpwrite_fd(int fd, const void *buf, size_t n, uint64_t off) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t put = 0;
    while (put < n) {
        int64_t w = sys_pwrite(fd, p + put, n - put, off + (uint64_t)put);
        if (w == -4) continue;
        if (w <= 0) return -1;
        put += (size_t)w;
    }
    return (int64_t)put;
}

static void prints(int fd, const char *s) { xwrite_fd(fd, s, xstrlen(s)); }
static void print_u64(int fd, uint64_t v) {
    char buf[24];
    int i = 24;
    if (v == 0) { xwrite_fd(fd, "0", 1); return; }
    while (v) { buf[--i] = (char)('0' + (v % 10)); v /= 10; }
    xwrite_fd(fd, buf + i, (size_t)(24 - i));
}

static uint16_t be16(const uint8_t *p) { return (uint16_t)((p[0] << 8) | p[1]); }
static uint32_t be32(const uint8_t *p) {
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8)  | (uint32_t)p[3];
}
static uint64_t be64(const uint8_t *p) {
    return ((uint64_t)be32(p) << 32) | (uint64_t)be32(p + 4);
}
static uint32_t le32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) |
           ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static uint64_t le64(const uint8_t *p) {
    return (uint64_t)le32(p) | ((uint64_t)le32(p + 4) << 32);
}

/* ---------------- CRC32 (LE & BE), CRC64 (ECMA), SHA-256 ---------------- */

static uint32_t crc32_le(uint32_t crc, const uint8_t *buf, size_t len) {
    crc = ~crc;
    for (size_t i = 0; i < len; i++) {
        crc ^= buf[i];
        for (int b = 0; b < 8; b++)
            crc = (crc >> 1) ^ ((crc & 1) ? 0xedb88320U : 0U);
    }
    return ~crc;
}

static uint32_t crc32_be(uint32_t crc, uint8_t byte) {
    crc ^= ((uint32_t)byte << 24);
    for (int b = 0; b < 8; b++)
        crc = (crc & 0x80000000U) ? ((crc << 1) ^ 0x04c11db7U) : (crc << 1);
    return crc;
}

static uint64_t crc64_le(uint64_t crc, const uint8_t *buf, size_t len) {
    crc = ~crc;
    for (size_t i = 0; i < len; i++) {
        crc ^= buf[i];
        for (int b = 0; b < 8; b++)
            crc = (crc >> 1) ^ ((crc & 1) ? 0xc96c5795d7870f42ULL : 0ULL);
    }
    return ~crc;
}

typedef struct {
    uint32_t state[8];
    uint64_t bitlen;
    uint8_t buf[64];
    uint32_t datalen;
} sha256_ctx_t;

static const uint32_t SHA256_K[64] = {
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2
};

static inline uint32_t ror32(uint32_t x, uint32_t n) { return (x >> n) | (x << (32 - n)); }

static void sha256_transform(sha256_ctx_t *ctx, const uint8_t d[64]) {
    uint32_t m[64], a, b, c, dd, e, f, g, h, t1, t2;
    for (int i = 0; i < 16; i++) m[i] = be32(d + i * 4);
    for (int i = 16; i < 64; i++) {
        uint32_t s0 = ror32(m[i-15], 7) ^ ror32(m[i-15], 18) ^ (m[i-15] >> 3);
        uint32_t s1 = ror32(m[i-2], 17) ^ ror32(m[i-2], 19) ^ (m[i-2] >> 10);
        m[i] = m[i-16] + s0 + m[i-7] + s1;
    }
    a = ctx->state[0]; b = ctx->state[1]; c = ctx->state[2]; dd = ctx->state[3];
    e = ctx->state[4]; f = ctx->state[5]; g = ctx->state[6]; h = ctx->state[7];
    for (int i = 0; i < 64; i++) {
        uint32_t S1 = ror32(e, 6) ^ ror32(e, 11) ^ ror32(e, 25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        t1 = h + S1 + ch + SHA256_K[i] + m[i];
        uint32_t S0 = ror32(a, 2) ^ ror32(a, 13) ^ ror32(a, 22);
        uint32_t maj = (a & b) ^ (a & c) ^ (b & c);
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

static void sha256_update(sha256_ctx_t *ctx, const uint8_t *data, size_t len) {
    for (size_t i = 0; i < len; i++) {
        ctx->buf[ctx->datalen++] = data[i];
        if (ctx->datalen == 64) {
            sha256_transform(ctx, ctx->buf);
            ctx->bitlen += 512;
            ctx->datalen = 0;
        }
    }
}

static void sha256_final(sha256_ctx_t *ctx, uint8_t out[32]) {
    uint32_t i = ctx->datalen;
    ctx->buf[i++] = 0x80;
    if (i > 56) {
        while (i < 64) ctx->buf[i++] = 0;
        sha256_transform(ctx, ctx->buf);
        i = 0;
    }
    while (i < 56) ctx->buf[i++] = 0;
    ctx->bitlen += (uint64_t)ctx->datalen * 8ULL;
    for (int j = 0; j < 8; j++) ctx->buf[63 - j] = (uint8_t)(ctx->bitlen >> (j * 8));
    sha256_transform(ctx, ctx->buf);
    for (int j = 0; j < 8; j++) {
        out[j * 4 + 0] = (uint8_t)(ctx->state[j] >> 24);
        out[j * 4 + 1] = (uint8_t)(ctx->state[j] >> 16);
        out[j * 4 + 2] = (uint8_t)(ctx->state[j] >> 8);
        out[j * 4 + 3] = (uint8_t)(ctx->state[j]);
    }
}

/* ---------------- Buffered input slice & extent output sink ---------------- */

#define SLICE_BUF_SZ 65536
typedef struct {
    int fd;
    uint64_t base_off;
    uint64_t len;
    uint64_t pos;
    uint32_t buf_pos;
    uint32_t buf_len;
    int hash_in;
    sha256_ctx_t sha;
    uint8_t buf[SLICE_BUF_SZ];
} slice_in_t;

static int slice_init(slice_in_t *in, int fd, uint64_t off, uint64_t len, int hash_in) {
    in->fd = fd;
    in->base_off = off;
    in->len = len;
    in->pos = 0;
    in->buf_pos = 0;
    in->buf_len = 0;
    in->hash_in = hash_in;
    if (hash_in) sha256_init(&in->sha);
    return 0;   /* reads are pread64: the shared file offset is never used */
}

static int slice_refill(slice_in_t *in) {
    if (in->pos >= in->len) return 0;
    uint64_t rem = in->len - in->pos;
    size_t want = rem > SLICE_BUF_SZ ? SLICE_BUF_SZ : (size_t)rem;
    int64_t r = xpread_fd(in->fd, in->buf, want, in->base_off + in->pos);
    if (r <= 0) return -1;
    if (in->hash_in) sha256_update(&in->sha, in->buf, (size_t)r);
    in->buf_pos = 0;
    in->buf_len = (uint32_t)r;
    in->pos += (uint64_t)r;
    return 1;
}

static inline int slice_getc(slice_in_t *in, uint8_t *out) {
    if (in->buf_pos >= in->buf_len) {
        if (slice_refill(in) <= 0) return -1;
    }
    *out = in->buf[in->buf_pos++];
    return 0;
}

static int slice_read(slice_in_t *in, uint8_t *dst, size_t n) {
    while (n > 0) {
        if (in->buf_pos >= in->buf_len) {
            if (slice_refill(in) <= 0) return -1;
        }
        size_t avail = in->buf_len - in->buf_pos;
        size_t take = n < avail ? n : avail;
        memcpy(dst, in->buf + in->buf_pos, take);
        in->buf_pos += (uint32_t)take;
        dst += take;
        n -= take;
    }
    return 0;
}

static uint64_t slice_consumed(const slice_in_t *in) {
    return in->pos - (uint64_t)(in->buf_len - in->buf_pos);
}

#define MAX_EXTENTS 256
typedef struct {
    uint64_t start_block;
    uint64_t num_blocks;
} extent_t;

typedef struct {
    int out_fd;
    uint64_t block_size;
    uint64_t part_size;
    const extent_t *exts;
    uint32_t n_exts;
    uint32_t cur_ext;
    uint64_t ext_rem;
    uint64_t ext_file_off;
    uint32_t blk_check_id;
    uint32_t blk_crc32;
    uint64_t blk_crc64;
    sha256_ctx_t blk_sha;
    uint8_t wbuf[65536];
    uint32_t wpos;
    uint64_t wbase;
    uint8_t *cap_buf;
    uint32_t cap_alloc;
    uint32_t cap_len;
    int cap_on;
} ext_sink_t;

static int sink_flush(ext_sink_t *s) {
    if (s->wpos == 0) return 0;
    /* pwrite64 at an explicit offset: workers never move the shared offset. */
    if (xpwrite_fd(s->out_fd, s->wbuf, s->wpos, s->wbase) < 0) return -1;
    s->wpos = 0;
    return 0;
}

static int sink_init(ext_sink_t *s, int out_fd, uint64_t block_size, uint64_t part_size,
                     const extent_t *exts, uint32_t n_exts) {
    if (n_exts == 0) return -1;
    s->out_fd = out_fd;
    s->block_size = block_size;
    s->part_size = part_size;
    s->exts = exts;
    s->n_exts = n_exts;
    s->cur_ext = 0;
    s->ext_file_off = exts[0].start_block * block_size;
    s->ext_rem = exts[0].num_blocks * block_size;
    s->blk_check_id = 0;
    s->wpos = 0;
    s->wbase = s->ext_file_off;
    s->cap_buf = NULL;
    s->cap_alloc = 0;
    s->cap_len = 0;
    s->cap_on = 0;
    return 0;
}

static void sink_begin_check(ext_sink_t *s, uint32_t check_id) {
    s->blk_check_id = check_id;
    s->blk_crc32 = 0;
    s->blk_crc64 = 0;
    if (check_id == 10) sha256_init(&s->blk_sha);
}

static int sink_cap_append(ext_sink_t *s, const uint8_t *data, size_t n) {
    if (s->cap_len + (uint64_t)n > (uint64_t)s->cap_alloc) {
        size_t newcap = s->cap_alloc ? (size_t)s->cap_alloc : (4U << 20);
        while (newcap < (size_t)s->cap_len + n) {
            if (newcap > (1U << 30)) return -1;
            newcap <<= 1;
        }
        newcap = (newcap + 4095U) & ~(size_t)4095U;
        uint8_t *nb = (uint8_t *)sys_mmap(newcap);
        if (!nb) return -1;
        if (s->cap_buf && s->cap_len) memcpy(nb, s->cap_buf, s->cap_len);
        if (s->cap_buf) sys_munmap(s->cap_buf, (size_t)s->cap_alloc);
        s->cap_buf = nb;
        s->cap_alloc = (uint32_t)newcap;
    }
    if (n) memcpy(s->cap_buf + s->cap_len, data, n);
    s->cap_len += (uint32_t)n;
    return 0;
}

static int sink_write(ext_sink_t *s, const uint8_t *data, size_t n) {
    if (s->cap_on) return sink_cap_append(s, data, n);
    if (s->blk_check_id == 1) s->blk_crc32 = crc32_le(s->blk_crc32, data, n);
    else if (s->blk_check_id == 4) s->blk_crc64 = crc64_le(s->blk_crc64, data, n);
    else if (s->blk_check_id == 10) sha256_update(&s->blk_sha, data, n);

    while (n > 0) {
        while (s->ext_rem == 0) {
            if (sink_flush(s) < 0) return -1;
            s->cur_ext++;
            if (s->cur_ext >= s->n_exts) return -1;
            s->ext_file_off = s->exts[s->cur_ext].start_block * s->block_size;
            s->ext_rem = s->exts[s->cur_ext].num_blocks * s->block_size;
            s->wbase = s->ext_file_off;
        }
        size_t take = n < s->ext_rem ? n : (size_t)s->ext_rem;
        if (s->ext_file_off < s->part_size) {
            uint64_t p_rem = s->part_size - s->ext_file_off;
            size_t wt = take < p_rem ? take : (size_t)p_rem;
            size_t off = 0;
            while (off < wt) {
                if (s->wpos == 0) s->wbase = s->ext_file_off + off;
                size_t space = sizeof(s->wbuf) - s->wpos;
                size_t cp = (wt - off) < space ? (wt - off) : space;
                memcpy(s->wbuf + s->wpos, data + off, cp);
                s->wpos += (uint32_t)cp;
                off += cp;
                if (s->wpos == sizeof(s->wbuf) && sink_flush(s) < 0) return -1;
            }
        }
        s->ext_file_off += take;
        s->ext_rem -= take;
        data += take;
        n -= take;
    }
    return 0;
}

/* ---------------- XZ / LZMA2 Decoder ---------------- */

#define RC_TOP_VALUE (1U << 24)
#define PROB_INIT    1024U

typedef struct {
    uint16_t is_match[12][16];
    uint16_t is_rep[12];
    uint16_t is_rep_g0[12];
    uint16_t is_rep_g1[12];
    uint16_t is_rep_g2[12];
    uint16_t is_rep0_long[12][16];
    uint16_t pos_slot[4][64];
    uint16_t spec_pos[128];
    uint16_t align[16];
    struct {
        uint16_t choice, choice2;
        uint16_t low[16][8];
        uint16_t mid[16][8];
        uint16_t high[256];
    } len_dec, rep_len_dec;
    uint16_t lit_probs[16 * 0x300];

    uint32_t range, code;
    uint64_t comp_rem;
    uint32_t state, rep0, rep1, rep2, rep3;
    uint32_t lc, lp, pb;
    int props_set;

    uint8_t *dict;
    uint32_t dict_size;
    uint32_t dict_pos;
    uint32_t processed_pos;
} lzma2_dec_t;

static void lzma_init_probs(lzma2_dec_t *d) {
    uint16_t *p = (uint16_t *)d;
    size_t n = offsetof(lzma2_dec_t, range) / sizeof(uint16_t);
    for (size_t i = 0; i < n; i++) p[i] = PROB_INIT;
    d->state = 0;
    d->rep0 = d->rep1 = d->rep2 = d->rep3 = 0;
}

static inline int rc_norm(lzma2_dec_t *d, slice_in_t *in) {
    if (d->range < RC_TOP_VALUE) {
        if (d->comp_rem == 0) return -1;
        uint8_t b;
        if (slice_getc(in, &b) < 0) return -1;
        d->comp_rem--;
        d->range <<= 8;
        d->code = (d->code << 8) | b;
    }
    return 0;
}

static inline int rc_bit(lzma2_dec_t *d, slice_in_t *in, uint16_t *prob, int *out_bit) {
    if (rc_norm(d, in) < 0) return -1;
    uint32_t p = *prob;
    uint32_t bound = (d->range >> 11) * p;
    if (d->code < bound) {
        d->range = bound;
        *prob = (uint16_t)(p + ((2048U - p) >> 5));
        *out_bit = 0;
    } else {
        d->range -= bound;
        d->code -= bound;
        *prob = (uint16_t)(p - (p >> 5));
        *out_bit = 1;
    }
    return 0;
}

static inline int rc_direct_bits(lzma2_dec_t *d, slice_in_t *in, uint32_t nbits, uint32_t *out) {
    uint32_t res = 0;
    for (uint32_t i = 0; i < nbits; i++) {
        if (rc_norm(d, in) < 0) return -1;
        d->range >>= 1;
        uint32_t t = (d->code - d->range) >> 31;
        d->code -= d->range & (t - 1U);
        res = (res << 1) | (1U - t);
    }
    *out = res;
    return 0;
}

static inline int rc_tree(lzma2_dec_t *d, slice_in_t *in, uint16_t *probs, uint32_t nbits, uint32_t *out) {
    uint32_t m = 1;
    for (uint32_t i = 0; i < nbits; i++) {
        int b;
        if (rc_bit(d, in, &probs[m], &b) < 0) return -1;
        m = (m << 1) | (uint32_t)b;
    }
    *out = m - (1U << nbits);
    return 0;
}

static inline int rc_rev_tree(lzma2_dec_t *d, slice_in_t *in, uint16_t *probs, uint32_t nbits, uint32_t *out) {
    uint32_t m = 1, sym = 0;
    for (uint32_t i = 0; i < nbits; i++) {
        int b;
        if (rc_bit(d, in, &probs[m], &b) < 0) return -1;
        m = (m << 1) | (uint32_t)b;
        sym |= ((uint32_t)b << i);
    }
    *out = sym;
    return 0;
}

static int rc_len(lzma2_dec_t *d, slice_in_t *in, int is_rep, uint32_t pos_state, uint32_t *out) {
    uint16_t *c1 = is_rep ? &d->rep_len_dec.choice : &d->len_dec.choice;
    uint16_t *c2 = is_rep ? &d->rep_len_dec.choice2 : &d->len_dec.choice2;
    int b;
    if (rc_bit(d, in, c1, &b) < 0) return -1;
    if (b == 0) {
        return rc_tree(d, in, is_rep ? d->rep_len_dec.low[pos_state] : d->len_dec.low[pos_state], 3, out);
    }
    if (rc_bit(d, in, c2, &b) < 0) return -1;
    uint32_t v;
    if (b == 0) {
        if (rc_tree(d, in, is_rep ? d->rep_len_dec.mid[pos_state] : d->len_dec.mid[pos_state], 3, &v) < 0) return -1;
        *out = 8 + v;
        return 0;
    }
    if (rc_tree(d, in, is_rep ? d->rep_len_dec.high : d->len_dec.high, 8, &v) < 0) return -1;
    *out = 16 + v;
    return 0;
}

static inline uint8_t dict_get(const lzma2_dec_t *d, uint32_t dist1) {
    /* dist1 is 1-based distance */
    uint32_t idx = (d->dict_pos >= dist1) ? (d->dict_pos - dist1)
                                           : (d->dict_size + d->dict_pos - dist1);
    return d->dict[idx];
}

static int dict_flush_chunk(lzma2_dec_t *d, ext_sink_t *sink, uint32_t *flushed_pos) {
    if (d->dict_pos > *flushed_pos) {
        if (sink_write(sink, d->dict + *flushed_pos, d->dict_pos - *flushed_pos) < 0) return -1;
        *flushed_pos = d->dict_pos;
    }
    return 0;
}

static int fail_msg(const char *m) { prints(2, "payload_tool: "); prints(2, m); prints(2, "\n"); return -1; }

static int lzma2_decode_block(lzma2_dec_t *d, slice_in_t *in, ext_sink_t *sink) {
    uint32_t flushed_pos = 0;
    d->dict_pos = 0;
    d->processed_pos = 0;
    d->props_set = 0;
    lzma_init_probs(d);

    for (;;) {
        uint8_t ctrl;
        if (slice_getc(in, &ctrl) < 0) return fail_msg("lzma2 eof ctrl");
        if (ctrl == 0x00) {
            if (dict_flush_chunk(d, sink, &flushed_pos) < 0) return fail_msg("lzma2 flush");
            return 0;
        }
        if (ctrl <= 0x02) {
            /* Uncompressed chunk */
            uint8_t szb[2];
            if (slice_read(in, szb, 2) < 0) return fail_msg("lzma2 uncomp hdr");
            uint32_t usize = ((uint32_t)be16(szb)) + 1U;
            if (ctrl == 0x01) {
                if (dict_flush_chunk(d, sink, &flushed_pos) < 0) return fail_msg("lzma2 uflush");
                d->dict_pos = 0;
                d->processed_pos = 0;
                flushed_pos = 0;
            }
            while (usize > 0) {
                uint32_t space = d->dict_size - d->dict_pos;
                uint32_t take = usize < space ? usize : space;
                if (slice_read(in, d->dict + d->dict_pos, take) < 0) return fail_msg("lzma2 uread");
                d->dict_pos += take;
                d->processed_pos += take;
                usize -= take;
                if (d->dict_pos == d->dict_size) {
                    if (dict_flush_chunk(d, sink, &flushed_pos) < 0) return fail_msg("lzma2 uwflush");
                    d->dict_pos = 0;
                    flushed_pos = 0;
                }
            }
            continue;
        }
        if (ctrl < 0x80) return fail_msg("lzma2 bad ctrl");

        /* Compressed LZMA chunk */
        uint8_t hdr[4];
        if (slice_read(in, hdr, 4) < 0) return fail_msg("lzma2 chdr");
        uint32_t usize = (((uint32_t)(ctrl & 0x1f) << 16) | be16(hdr)) + 1U;
        uint32_t csize = (uint32_t)be16(hdr + 2) + 1U;
        int reset_mode = (ctrl >> 5) & 3;
        if (reset_mode == 3) {
            if (dict_flush_chunk(d, sink, &flushed_pos) < 0) return fail_msg("lzma2 cflush");
            d->dict_pos = 0;
            d->processed_pos = 0;
            flushed_pos = 0;
        }
        if (reset_mode >= 2) {
            uint8_t prop;
            if (slice_getc(in, &prop) < 0) return fail_msg("lzma2 prop eof");
            if (prop >= 9 * 5 * 5) return fail_msg("lzma2 bad prop");
            d->lc = prop % 9; prop /= 9;
            d->lp = prop % 5; d->pb = prop / 5;
            if (d->lc + d->lp > 4) return fail_msg("lzma2 lc+lp>4");
            d->props_set = 1;
        } else if (!d->props_set) {
            return fail_msg("lzma2 no props");
        }
        if (reset_mode >= 1) lzma_init_probs(d);

        /* Range coder init */
        uint8_t rc_init[5];
        if (csize < 5 || slice_read(in, rc_init, 5) < 0 || rc_init[0] != 0) return fail_msg("lzma2 rc_init");
        d->range = 0xFFFFFFFFU;
        d->code = be32(rc_init + 1);
        d->comp_rem = csize - 5;

        uint32_t pos_mask = (1U << d->pb) - 1U;
        uint32_t lp_mask = (1U << d->lp) - 1U;
        uint32_t rem = usize;

        while (rem > 0) {
            uint32_t pstate = d->processed_pos & pos_mask;
            int bit;
            if (rc_bit(d, in, &d->is_match[d->state][pstate], &bit) < 0) return fail_msg("lzma2 is_match");
            if (bit == 0) {
                uint8_t prev = (d->processed_pos == 0) ? 0 : dict_get(d, 1);
                uint32_t lidx = ((d->processed_pos & lp_mask) << d->lc) | ((uint32_t)prev >> (8 - d->lc));
                uint16_t *probs = &d->lit_probs[lidx * 0x300];
                uint32_t sym = 1;
                if (d->state >= 7) {
                    if (d->rep0 >= d->dict_size || d->rep0 >= d->processed_pos) return fail_msg("lzma2 lit rep");
                    uint8_t mbyte = dict_get(d, d->rep0 + 1U);
                    while (sym < 0x100) {
                        uint32_t mb = ((mbyte >> 7) & 1U);
                        mbyte <<= 1;
                        int lb;
                        if (rc_bit(d, in, &probs[((1U + mb) << 8) + sym], &lb) < 0) return fail_msg("lzma2 mlit");
                        sym = (sym << 1) | (uint32_t)lb;
                        if (mb != (uint32_t)lb) break;
                    }
                    while (sym < 0x100) {
                        int lb;
                        if (rc_bit(d, in, &probs[sym], &lb) < 0) return fail_msg("lzma2 lit2");
                        sym = (sym << 1) | (uint32_t)lb;
                    }
                } else {
                    while (sym < 0x100) {
                        int lb;
                        if (rc_bit(d, in, &probs[sym], &lb) < 0) return fail_msg("lzma2 lit1");
                        sym = (sym << 1) | (uint32_t)lb;
                    }
                }
                d->dict[d->dict_pos++] = (uint8_t)(sym & 0xff);
                d->processed_pos++;
                rem--;
                d->state = (d->state < 4) ? 0 : (d->state < 10 ? d->state - 3 : d->state - 6);
                if (d->dict_pos == d->dict_size) {
                    if (dict_flush_chunk(d, sink, &flushed_pos) < 0) return fail_msg("lzma2 dflush1");
                    d->dict_pos = 0; flushed_pos = 0;
                }
            } else {
                uint32_t mlen = 0;
                if (rc_bit(d, in, &d->is_rep[d->state], &bit) < 0) return fail_msg("lzma2 is_rep");
                if (bit == 0) {
                    d->rep3 = d->rep2; d->rep2 = d->rep1; d->rep1 = d->rep0;
                    if (rc_len(d, in, 0, pstate, &mlen) < 0) return fail_msg("lzma2 len");
                    mlen += 2;
                    d->state = d->state < 7 ? 7 : 10;
                    uint32_t pslot;
                    uint32_t l2p = (mlen - 2 < 4) ? (mlen - 2) : 3;
                    if (rc_tree(d, in, d->pos_slot[l2p], 6, &pslot) < 0) return fail_msg("lzma2 pslot");
                    if (pslot < 4) {
                        d->rep0 = pslot;
                    } else {
                        uint32_t ndb = (pslot >> 1) - 1;
                        uint32_t dist = (2U | (pslot & 1U)) << ndb;
                        uint32_t extra = 0;
                        if (pslot < 14) {
                            if (rc_rev_tree(d, in, &d->spec_pos[dist - pslot], ndb, &extra) < 0) return fail_msg("lzma2 spec");
                            d->rep0 = dist + extra;
                        } else {
                            uint32_t dbits = 0, abits = 0;
                            if (rc_direct_bits(d, in, ndb - 4, &dbits) < 0) return fail_msg("lzma2 dbits");
                            if (rc_rev_tree(d, in, d->align, 4, &abits) < 0) return fail_msg("lzma2 align");
                            d->rep0 = dist + (dbits << 4) + abits;
                        }
                    }
                    if (d->rep0 >= d->dict_size || d->rep0 >= d->processed_pos) return fail_msg("lzma2 dist");
                } else {
                    if (rc_bit(d, in, &d->is_rep_g0[d->state], &bit) < 0) return fail_msg("lzma2 g0");
                    if (bit == 0) {
                        if (rc_bit(d, in, &d->is_rep0_long[d->state][pstate], &bit) < 0) return fail_msg("lzma2 g0l");
                        if (bit == 0) {
                            if (d->rep0 >= d->dict_size || d->rep0 >= d->processed_pos) return fail_msg("lzma2 srep dist");
                            d->state = d->state < 7 ? 9 : 11;
                            mlen = 1;
                            goto copy_match;
                        }
                    } else {
                        uint32_t dist;
                        if (rc_bit(d, in, &d->is_rep_g1[d->state], &bit) < 0) return fail_msg("lzma2 g1");
                        if (bit == 0) {
                            dist = d->rep1;
                        } else {
                            if (rc_bit(d, in, &d->is_rep_g2[d->state], &bit) < 0) return fail_msg("lzma2 g2");
                            if (bit == 0) dist = d->rep2;
                            else { dist = d->rep3; d->rep3 = d->rep2; }
                            d->rep2 = d->rep1;
                        }
                        d->rep1 = d->rep0;
                        d->rep0 = dist;
                    }
                    if (rc_len(d, in, 1, pstate, &mlen) < 0) return fail_msg("lzma2 rlen");
                    mlen += 2;
                    d->state = d->state < 7 ? 8 : 11;
                }
            copy_match:
                if (mlen > rem || d->rep0 >= d->dict_size || d->rep0 >= d->processed_pos) return fail_msg("lzma2 copylen");
                while (mlen > 0) {
                    d->dict[d->dict_pos] = dict_get(d, d->rep0 + 1U);
                    d->dict_pos++;
                    d->processed_pos++;
                    rem--;
                    mlen--;
                    if (d->dict_pos == d->dict_size) {
                        if (dict_flush_chunk(d, sink, &flushed_pos) < 0) return fail_msg("lzma2 dflush2");
                        d->dict_pos = 0; flushed_pos = 0;
                    }
                }
            }
        }
        if (rc_norm(d, in) < 0 || d->comp_rem != 0) return fail_msg("lzma2 rc_end");
    }
}

static int xz_vli_mem(const uint8_t *p, size_t len, size_t *off, uint64_t *val) {
    uint64_t v = 0;
    uint32_t sh = 0;
    while (*off < len) {
        uint8_t b = p[(*off)++];
        v |= ((uint64_t)(b & 0x7f)) << sh;
        if ((b & 0x80) == 0) { *val = v; return 0; }
        sh += 7;
        if (sh >= 63) return -1;
    }
    return -1;
}

static int xz_vli_stream(slice_in_t *in, uint64_t *val) {
    uint64_t v = 0;
    uint32_t sh = 0;
    for (;;) {
        uint8_t b;
        if (slice_getc(in, &b) < 0) return -1;
        v |= ((uint64_t)(b & 0x7f)) << sh;
        if ((b & 0x80) == 0) { *val = v; return 0; }
        sh += 7;
        if (sh >= 63) return -1;
    }
}

static void bcj_armthumb_decode(uint8_t *buf, size_t size) {
    if (size < 4) return;
    size_t end = size - 4;
    size_t i;
    for (i = 0; i <= end; i += 2) {
        if ((buf[i + 1] & 0xF8U) == 0xF0U && (buf[i + 3] & 0xF8U) == 0xF8U) {
            uint32_t src = (((uint32_t)buf[i + 1] & 7U) << 19)
                | ((uint32_t)buf[i] << 11)
                | (((uint32_t)buf[i + 3] & 7U) << 8)
                | (uint32_t)buf[i + 2];
            src <<= 1;
            uint32_t dest = src - ((uint32_t)i + 4U);
            dest >>= 1;
            buf[i + 1] = (uint8_t)(0xF0U | ((dest >> 19) & 7U));
            buf[i]     = (uint8_t)(dest >> 11);
            buf[i + 3] = (uint8_t)(0xF8U | ((dest >> 8) & 7U));
            buf[i + 2] = (uint8_t)(dest);
            i += 2;
        }
    }
}

static int xz_decode_stream(slice_in_t *in, ext_sink_t *sink) {
    uint8_t shdr[12];
    if (slice_read(in, shdr, 12) < 0) return fail_msg("xz shdr read");
    if (memcmp(shdr, "\xfd" "7zXZ\0", 6) != 0) return fail_msg("xz bad magic");
    if (shdr[6] != 0 || crc32_le(0, shdr + 6, 2) != le32(shdr + 8)) return fail_msg("xz shdr crc");
    uint32_t check_id = shdr[7] & 0x0f;
    size_t check_sz = (check_id == 0) ? 0 : (check_id == 1) ? 4 : (check_id == 4) ? 8 : (check_id == 10) ? 32 : 999;
    if (check_sz == 999) return fail_msg("xz bad checkid");

    uint8_t *dict = NULL;
    size_t dict_cap = 0;
    lzma2_dec_t *dec = (lzma2_dec_t *)sys_mmap(sizeof(lzma2_dec_t));
    if (!dec) return fail_msg("xz mmap dec");

    int rc = -1;
    for (;;) {
        uint8_t b0;
        if (slice_getc(in, &b0) < 0) { fail_msg("xz blk eof"); goto out; }
        if (b0 == 0x00) {
            /* Stream Index */
            uint64_t nrec = 0;
            if (xz_vli_stream(in, &nrec) < 0) { fail_msg("xz idx nrec"); goto out; }
            for (uint64_t i = 0; i < nrec; i++) {
                uint64_t u1, u2;
                if (xz_vli_stream(in, &u1) < 0 || xz_vli_stream(in, &u2) < 0) { fail_msg("xz idx rec"); goto out; }
            }
            while ((slice_consumed(in) & 3U) != 0) {
                uint8_t pad;
                if (slice_getc(in, &pad) < 0) { fail_msg("xz idx pad"); goto out; }
            }
            uint8_t tail[16]; /* 4-byte index CRC32 + 12-byte stream footer */
            if (slice_read(in, tail, 16) < 0) { fail_msg("xz tail"); goto out; }
            if (tail[14] != 'Y' || tail[15] != 'Z') { fail_msg("xz bad YZ"); goto out; }
            rc = 0;
            break;
        }

        size_t bh_sz = ((size_t)b0 + 1U) * 4U;
        uint8_t bh[1024];
        bh[0] = b0;
        if (slice_read(in, bh + 1, bh_sz - 1) < 0) { fail_msg("xz bh read"); goto out; }
        if (crc32_le(0, bh, bh_sz - 4) != le32(bh + bh_sz - 4)) { fail_msg("xz bh crc"); goto out; }

        uint8_t bflags = bh[1];
        uint32_t nfilt = (bflags & 3U) + 1U;
        if (nfilt > 2) { fail_msg("xz nfilt>2"); goto out; }
        size_t boff = 2;
        uint64_t tmp;
        if ((bflags & 0x40) && xz_vli_mem(bh, bh_sz - 4, &boff, &tmp) < 0) { fail_msg("xz cs vli"); goto out; }
        if ((bflags & 0x80) && xz_vli_mem(bh, bh_sz - 4, &boff, &tmp) < 0) { fail_msg("xz us vli"); goto out; }
        uint64_t fid = 0, fpsz = 0;
        if (xz_vli_mem(bh, bh_sz - 4, &boff, &fid) < 0 ||
            xz_vli_mem(bh, bh_sz - 4, &boff, &fpsz) < 0) { fail_msg("xz fvli"); goto out; }
        int bcj = 0;
        if (fid == 0x08) {
            /* BCJ ARM-Thumb (props size 0) followed by LZMA2. */
            if (nfilt != 2 || fpsz != 0) { fail_msg("xz armthumb chain"); goto out; }
            uint64_t fid2 = 0, fpsz2 = 0;
            if (xz_vli_mem(bh, bh_sz - 4, &boff, &fid2) < 0 ||
                xz_vli_mem(bh, bh_sz - 4, &boff, &fpsz2) < 0) { fail_msg("xz fvli2"); goto out; }
            if (fid2 != 0x21 || fpsz2 != 1 || boff >= bh_sz - 4) { fail_msg("xz filter2!=lzma2"); goto out; }
            bcj = 8;
            fid = fid2; fpsz = fpsz2;
        } else if (nfilt != 1 || fid != 0x21 || fpsz != 1 || boff >= bh_sz - 4) {
            fail_msg("xz filter!=lzma2"); goto out;
        }

        uint8_t dprop = bh[boff] & 0x3f;
        if (dprop > 40) { fail_msg("xz dprop"); goto out; }
        uint32_t dict_size = (dprop == 40) ? 0xFFFFFFFFU : (((uint32_t)(2 | (dprop & 1))) << (dprop / 2 + 11));
        if (dict_size < 4096U) dict_size = 4096U;
        if (dict_size > 64U * 1024U * 1024U) dict_size = 64U * 1024U * 1024U;
        if (dict_size > dict_cap) {
            if (dict) sys_munmap(dict, dict_cap);
            dict_cap = (dict_size + 4095U) & ~4095U;
            dict = (uint8_t *)sys_mmap(dict_cap);
            if (!dict) { fail_msg("xz mmap dict"); goto out; }
        }
        dec->dict = dict;
        dec->dict_size = dict_size;

        uint64_t cstart = slice_consumed(in);
        sink_begin_check(sink, check_id);
        if (bcj) { sink->cap_on = 1; sink->cap_len = 0; }
        if (lzma2_decode_block(dec, in, sink) < 0) goto out;
        if (bcj) {
            sink->cap_on = 0;
            bcj_armthumb_decode(sink->cap_buf, sink->cap_len);
            if (sink_write(sink, sink->cap_buf, sink->cap_len) < 0) { fail_msg("xz bcj write"); goto out; }
            sink->cap_len = 0;
        }
        uint64_t clen = slice_consumed(in) - cstart;
        while ((clen & 3U) != 0) {
            uint8_t pad;
            if (slice_getc(in, &pad) < 0 || pad != 0) { fail_msg("xz blk pad"); goto out; }
            clen++;
        }
        if (check_sz > 0) {
            uint8_t chk[32];
            if (slice_read(in, chk, check_sz) < 0) { fail_msg("xz chk read"); goto out; }
            if (check_id == 1 && sink->blk_crc32 != le32(chk)) { fail_msg("xz crc32 mismatch"); goto out; }
            if (check_id == 4 && sink->blk_crc64 != le64(chk)) { fail_msg("xz crc64 mismatch"); goto out; }
            if (check_id == 10) {
                uint8_t digest[32];
                sha256_final(&sink->blk_sha, digest);
                if (memcmp(digest, chk, 32) != 0) { fail_msg("xz sha256 mismatch"); goto out; }
            }
        }
        sink->blk_check_id = 0;
    }

out:
    sink->cap_on = 0;
    if (sink->cap_buf) { sys_munmap(sink->cap_buf, (size_t)sink->cap_alloc); sink->cap_buf = NULL; sink->cap_alloc = 0; sink->cap_len = 0; }
    if (dict) sys_munmap(dict, dict_cap);
    sys_munmap(dec, sizeof(lzma2_dec_t));
    return rc;
}

/* ---------------- bzip2 (REPLACE_BZ) Decoder ---------------- */

typedef struct {
    slice_in_t *in;
    uint64_t bit_buf;
    int bit_cnt;
} bz_bits_t;

static int bz_get_bits(bz_bits_t *bs, int n, uint32_t *out) {
    while (bs->bit_cnt < n) {
        uint8_t c;
        if (slice_getc(bs->in, &c) < 0) return -1;
        bs->bit_buf = (bs->bit_buf << 8) | (uint64_t)c;
        bs->bit_cnt += 8;
    }
    bs->bit_cnt -= n;
    uint64_t mask = (n == 32) ? 0xFFFFFFFFULL : ((1ULL << n) - 1ULL);
    *out = (uint32_t)((bs->bit_buf >> bs->bit_cnt) & mask);
    return 0;
}

typedef struct {
    uint8_t lens[258];
    int limit[24];
    int base[24];
    uint16_t perm[258];
    int minlen, maxlen;
} bz_huff_t;

static int bz_build_huff(bz_huff_t *h, int alpha) {
    int minl = 32, maxl = 0;
    for (int i = 0; i < alpha; i++) {
        if (h->lens[i] < minl) minl = h->lens[i];
        if (h->lens[i] > maxl) maxl = h->lens[i];
    }
    if (maxl > 20 || minl < 1) return -1;
    h->minlen = minl; h->maxlen = maxl;
    for (int i = 0; i < 24; i++) { h->base[i] = 0; h->limit[i] = -1; }
    int pp = 0;
    for (int len = minl; len <= maxl; len++) {
        for (int i = 0; i < alpha; i++) {
            if (h->lens[i] == len) h->perm[pp++] = (uint16_t)i;
        }
    }
    for (int i = 0; i < alpha; i++) h->base[h->lens[i] + 1]++;
    for (int i = 1; i < 23; i++) h->base[i] += h->base[i - 1];
    int vec = 0;
    for (int len = minl; len <= maxl; len++) {
        int nb = h->base[len + 1] - h->base[len];
        vec += nb;
        h->limit[len] = vec - 1;
        vec <<= 1;
    }
    for (int len = minl + 1; len <= maxl; len++)
        h->base[len] = ((h->limit[len - 1] + 1) << 1) - h->base[len];
    return 0;
}

static int bz_get_sym(bz_bits_t *bs, const bz_huff_t *h, uint32_t *out) {
    uint32_t zvec = 0;
    if (bz_get_bits(bs, h->minlen, &zvec) < 0) return -1;
    int zn = h->minlen;
    while ((int)zvec > h->limit[zn]) {
        zn++;
        if (zn > h->maxlen) return -1;
        uint32_t bit;
        if (bz_get_bits(bs, 1, &bit) < 0) return -1;
        zvec = (zvec << 1) | bit;
    }
    int idx = (int)zvec - h->base[zn];
    if (idx < 0 || idx >= 258) return -1;
    *out = h->perm[idx];
    return 0;
}

static int bzip2_decode_stream(slice_in_t *in, ext_sink_t *sink) {
    uint8_t hdr[4];
    if (slice_read(in, hdr, 4) < 0) return -1;
    if (hdr[0] != 'B' || hdr[1] != 'Z' || hdr[2] != 'h' || hdr[3] < '1' || hdr[3] > '9') return -1;
    uint32_t blk_max = 100000U * (uint32_t)(hdr[3] - '0');
    uint32_t *tt = (uint32_t *)sys_mmap((size_t)blk_max * sizeof(uint32_t));
    bz_huff_t *huffs = (bz_huff_t *)sys_mmap(6U * sizeof(bz_huff_t));
    uint8_t *selectors = (uint8_t *)sys_mmap(18002U);
    if (!tt || !huffs || !selectors) {
        sys_munmap(tt, (size_t)blk_max * sizeof(uint32_t));
        sys_munmap(huffs, 6U * sizeof(bz_huff_t));
        sys_munmap(selectors, 18002U);
        return -1;
    }

    bz_bits_t bs = { in, 0, 0 };
    uint32_t combined_crc = 0;
    int rc = -1;

    for (;;) {
        uint32_t mh = 0, ml = 0;
        if (bz_get_bits(&bs, 24, &mh) < 0 || bz_get_bits(&bs, 24, &ml) < 0) goto out;
        uint64_t magic = ((uint64_t)mh << 24) | (uint64_t)ml;
        if (magic == 0x177245385090ULL) {
            uint32_t scrc;
            if (bz_get_bits(&bs, 32, &scrc) < 0 || scrc != combined_crc) { fail_msg("bz end crc"); goto out; }
            rc = 0;
            break;
        }
        if (magic != 0x314159265359ULL) { fail_msg("bz bad blkmagic"); goto out; }

        uint32_t blk_crc, rand_bit, orig_ptr;
        if (bz_get_bits(&bs, 32, &blk_crc) < 0 ||
            bz_get_bits(&bs, 1, &rand_bit) < 0 ||
            bz_get_bits(&bs, 24, &orig_ptr) < 0) { fail_msg("bz bhdr"); goto out; }
        if (rand_bit != 0) { fail_msg("bz rand"); goto out; }

        uint32_t in_use16 = 0;
        uint8_t seq_to_unseq[256];
        int n_in_use = 0;
        if (bz_get_bits(&bs, 16, &in_use16) < 0) goto out;
        for (int i = 0; i < 16; i++) {
            if (in_use16 & (1U << (15 - i))) {
                uint32_t bits = 0;
                if (bz_get_bits(&bs, 16, &bits) < 0) goto out;
                for (int j = 0; j < 16; j++) {
                    if (bits & (1U << (15 - j))) seq_to_unseq[n_in_use++] = (uint8_t)(i * 16 + j);
                }
            }
        }
        if (n_in_use == 0) { fail_msg("bz n_in_use"); goto out; }
        int alpha = n_in_use + 2;
        int eob = alpha - 1;

        uint32_t n_groups = 0, n_sel = 0;
        if (bz_get_bits(&bs, 3, &n_groups) < 0 || bz_get_bits(&bs, 15, &n_sel) < 0) { fail_msg("bz hdr3"); goto out; }
        if (n_groups < 2 || n_groups > 6 || n_sel < 1 || n_sel > 18002) { fail_msg("bz ngroups"); goto out; }

        uint8_t sel_mtf[6];
        for (uint32_t i = 0; i < n_groups; i++) sel_mtf[i] = (uint8_t)i;
        for (uint32_t i = 0; i < n_sel; i++) {
            uint32_t j = 0, b;
            for (;;) {
                if (bz_get_bits(&bs, 1, &b) < 0) { fail_msg("bz sel1"); goto out; }
                if (!b) break;
                j++;
                if (j >= n_groups) { fail_msg("bz selj"); goto out; }
            }
            uint8_t tmp = sel_mtf[j];
            for (uint32_t k = j; k > 0; k--) sel_mtf[k] = sel_mtf[k - 1];
            sel_mtf[0] = tmp;
            selectors[i] = tmp;
        }

        for (uint32_t g = 0; g < n_groups; g++) {
            uint32_t curr = 0, b;
            if (bz_get_bits(&bs, 5, &curr) < 0) { fail_msg("bz cur0"); goto out; }
            for (int i = 0; i < alpha; i++) {
                for (;;) {
                    if (curr < 1 || curr > 20) { fail_msg("bz currange"); goto out; }
                    if (bz_get_bits(&bs, 1, &b) < 0) { fail_msg("bz curb1"); goto out; }
                    if (!b) break;
                    if (bz_get_bits(&bs, 1, &b) < 0) { fail_msg("bz curb2"); goto out; }
                    curr = b ? (curr - 1U) : (curr + 1U);
                }
                huffs[g].lens[i] = (uint8_t)curr;
            }
            if (bz_build_huff(&huffs[g], alpha) < 0) { fail_msg("bz bhuff"); goto out; }
        }

        uint8_t mtf[256];
        for (int i = 0; i < 256; i++) mtf[i] = (uint8_t)i;
        uint32_t unzftab[256];
        for (int i = 0; i < 256; i++) unzftab[i] = 0;

        uint32_t nblock = 0;
        int group_no = -1, group_pos = 0;
        const bz_huff_t *cur_huff = NULL;

        for (;;) {
            if (group_pos == 0) {
                group_no++;
                if ((uint32_t)group_no >= n_sel) { fail_msg("bz nsel1"); goto out; }
                cur_huff = &huffs[selectors[group_no]];
                group_pos = 50;
            }
            group_pos--;
            uint32_t sym = 0;
            if (bz_get_sym(&bs, cur_huff, &sym) < 0) { fail_msg("bz sym1"); goto out; }
            if ((int)sym == eob) break;

            if (sym <= 1) {
                uint32_t run_len = 0, weight = 1;
                for (;;) {
                    run_len += (sym + 1U) * weight;
                    weight <<= 1;
                    if (run_len > blk_max - nblock) { fail_msg("bz rlen"); goto out; }
                    if (group_pos == 0) {
                        group_no++;
                        if ((uint32_t)group_no >= n_sel) { fail_msg("bz nsel2"); goto out; }
                        cur_huff = &huffs[selectors[group_no]];
                        group_pos = 50;
                    }
                    group_pos--;
                    if (bz_get_sym(&bs, cur_huff, &sym) < 0) { fail_msg("bz sym2"); goto out; }
                    if (sym > 1) break;
                }
                uint8_t ch = seq_to_unseq[mtf[0]];
                unzftab[ch] += run_len;
                while (run_len--) tt[nblock++] = ch;
                if ((int)sym == eob) break;
            }

            if (nblock >= blk_max) { fail_msg("bz nblk"); goto out; }
            uint32_t idx = sym - 1;
            uint8_t tmp = mtf[idx];
            for (uint32_t j = idx; j > 0; j--) mtf[j] = mtf[j - 1];
            mtf[0] = tmp;
            uint8_t ch = seq_to_unseq[tmp];
            unzftab[ch]++;
            tt[nblock++] = ch;
        }

        if (orig_ptr >= nblock) { fail_msg("bz orig"); goto out; }
        uint32_t cftab[256], sum = 0;
        for (int i = 0; i < 256; i++) { cftab[i] = sum; sum += unzftab[i]; }
        for (uint32_t i = 0; i < nblock; i++) {
            uint8_t b = (uint8_t)(tt[i] & 0xff);
            tt[cftab[b]++] |= (i << 8);
        }

        /* Inverse BWT + RLE1 + block CRC32 */
        uint32_t tpos = tt[orig_ptr] >> 8;
        uint32_t calc_crc = 0xFFFFFFFFU;
        uint8_t obuf[4096];
        size_t opos = 0;
        int prev_ch = -1, run_cnt = 0;

        for (uint32_t i = 0; i < nblock; i++) {
            uint8_t b = (uint8_t)(tt[tpos] & 0xff);
            tpos = tt[tpos] >> 8;
            if (run_cnt == 4) {
                for (uint32_t k = 0; k < (uint32_t)b; k++) {
                    calc_crc = crc32_be(calc_crc, (uint8_t)prev_ch);
                    obuf[opos++] = (uint8_t)prev_ch;
                    if (opos == sizeof(obuf)) {
                        if (sink_write(sink, obuf, opos) < 0) { fail_msg("bz sw1"); goto out; }
                        opos = 0;
                    }
                }
                prev_ch = -1; run_cnt = 0;
            } else {
                if ((int)b == prev_ch) run_cnt++;
                else { prev_ch = b; run_cnt = 1; }
                calc_crc = crc32_be(calc_crc, b);
                obuf[opos++] = b;
                if (opos == sizeof(obuf)) {
                    if (sink_write(sink, obuf, opos) < 0) { fail_msg("bz sw2"); goto out; }
                    opos = 0;
                }
            }
        }
        if (opos > 0 && sink_write(sink, obuf, opos) < 0) { fail_msg("bz sw3"); goto out; }
        calc_crc = ~calc_crc;
        if (calc_crc != blk_crc) { fail_msg("bz blkcrc"); goto out; }
        combined_crc = ((combined_crc << 1) | (combined_crc >> 31)) ^ blk_crc;
    }

out:
    sys_munmap(tt, (size_t)blk_max * sizeof(uint32_t));
    sys_munmap(huffs, 6U * sizeof(bz_huff_t));
    sys_munmap(selectors, 18002U);
    return rc;
}

/* ---------------- Protobuf / CrAU v2 Manifest Walker ---------------- */

static int pb_varint(const uint8_t *b, size_t len, size_t *off, uint64_t *val) {
    uint64_t v = 0;
    uint32_t sh = 0;
    while (*off < len) {
        uint8_t c = b[(*off)++];
        v |= ((uint64_t)(c & 0x7f)) << sh;
        if ((c & 0x80) == 0) { *val = v; return 0; }
        sh += 7;
        if (sh >= 64) return -1;
    }
    return -1;
}

static int pb_next(const uint8_t *b, size_t len, size_t *off, uint32_t *fn,
                   uint32_t *wt, uint64_t *vint, const uint8_t **bptr, size_t *blen) {
    if (*off >= len) return 0;
    uint64_t tag = 0;
    if (pb_varint(b, len, off, &tag) < 0) return -1;
    *fn = (uint32_t)(tag >> 3);
    *wt = (uint32_t)(tag & 7);
    if (*wt == 0) {
        if (pb_varint(b, len, off, vint) < 0) return -1;
    } else if (*wt == 2) {
        uint64_t l = 0;
        if (pb_varint(b, len, off, &l) < 0 || l > len - *off) return -1;
        *bptr = b + *off;
        *blen = (size_t)l;
        *off += (size_t)l;
    } else if (*wt == 5) {
        if (4 > len - *off) return -1;
        *off += 4;
    } else if (*wt == 1) {
        if (8 > len - *off) return -1;
        *off += 8;
    } else {
        return -1;
    }
    return 1;
}

static void parse_part_info(const uint8_t *b, size_t len, uint64_t *out_sz,
                            uint8_t out_hash[32], int *has_hash) {
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(b, len, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 1 && wt == 0) *out_sz = v;
        else if (fn == 2 && wt == 2 && bl == 32) { memcpy(out_hash, bp, 32); *has_hash = 1; }
    }
}

static int parse_extent(const uint8_t *b, size_t len, extent_t *ext) {
    ext->start_block = 0; ext->num_blocks = 0;
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(b, len, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 1 && wt == 0) ext->start_block = v;
        else if (fn == 2 && wt == 0) ext->num_blocks = v;
    }
    return ext->num_blocks > 0 ? 0 : -1;
}

/* Offset of the payload inside the file (>0 when it sits inside a ZIP). */
static uint64_t g_base = 0;
static const char *g_root = "";
static int g_status_fd = -1;
static char **g_envp = NULL;

static int starts_with(const char *s, const char *p);
static void path_join(char *out, size_t cap, const char *a, const char *b);
static uint64_t uptime_ms(void);

static void resolve_path(char *out, size_t cap, const char *abs_path) {
    if (g_root[0]) path_join(out, cap, g_root, abs_path);
    else path_join(out, cap, "", abs_path);
}

static int open_payload(const char *path, int *out_fd, uint8_t **out_man,
                        size_t *out_mansz, uint64_t *out_dstart) {
    int fd = sys_open(path, O_RDONLY, 0);
    if (fd < 0) { prints(2, "payload_tool: cannot open payload\n"); return -1; }
    if (g_base && sys_lseek(fd, (int64_t)g_base, SEEK_SET) < 0) {
        prints(2, "payload_tool: cannot seek to payload base\n");
        sys_close(fd); return -1;
    }
    uint8_t hdr[24];
    if (xread_fd(fd, hdr, 24) != 24 || memcmp(hdr, "CrAU", 4) != 0) {
        prints(2, "payload_tool: invalid CrAU magic\n");
        sys_close(fd); return -1;
    }
    uint64_t ver = be64(hdr + 4);
    uint64_t msz = be64(hdr + 12);
    uint32_t ssz = be32(hdr + 20);
    if (ver != 2 || msz == 0 || msz > 64ULL * 1024ULL * 1024ULL) {
        prints(2, "payload_tool: unsupported payload version or manifest size\n");
        sys_close(fd); return -1;
    }
    uint8_t *man = (uint8_t *)sys_mmap((size_t)((msz + 4095ULL) & ~4095ULL));
    if (!man || xread_fd(fd, man, (size_t)msz) != (int64_t)msz) {
        prints(2, "payload_tool: failed to read manifest\n");
        sys_munmap(man, (size_t)((msz + 4095ULL) & ~4095ULL));
        sys_close(fd); return -1;
    }
    *out_fd = fd; *out_man = man; *out_mansz = (size_t)msz;
    *out_dstart = g_base + 24ULL + msz + (uint64_t)ssz;
    return 0;
}

static int run_op(int pfd, uint64_t dstart, uint64_t bsize, uint64_t part_sz,
                  int out_fd, const uint8_t *opb, size_t oplen) {
    uint64_t type = 999, doff = 0, dlen = 0;
    int has_dhash = 0;
    uint8_t dhash[32];
    extent_t exts[MAX_EXTENTS];
    uint32_t n_exts = 0;

    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(opb, oplen, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 1 && wt == 0) type = v;
        else if (fn == 2 && wt == 0) doff = v;
        else if (fn == 3 && wt == 0) dlen = v;
        else if (fn == 6 && wt == 2) {
            if (n_exts >= MAX_EXTENTS || parse_extent(bp, bl, &exts[n_exts]) < 0) return -1;
            n_exts++;
        } else if (fn == 8 && wt == 2 && bl == 32) {
            memcpy(dhash, bp, 32); has_dhash = 1;
        }
    }
    if (n_exts == 0) return 0;

    ext_sink_t sink;
    if (sink_init(&sink, out_fd, bsize, part_sz, exts, n_exts) < 0) return fail_msg("sink_init");

    if (type == 6 || type == 7) {
        /* ZERO (6) and DISCARD (7): the extents carry no data. */
        static const uint8_t ZBUF[4096] = {0};
        for (uint32_t i = 0; i < n_exts; i++) {
            uint64_t bytes = exts[i].num_blocks * bsize;
            while (bytes > 0) {
                size_t chunk = bytes > sizeof(ZBUF) ? sizeof(ZBUF) : (size_t)bytes;
                if (sink_write(&sink, ZBUF, chunk) < 0) return fail_msg("zero write");
                bytes -= chunk;
            }
        }
        return sink_flush(&sink) < 0 ? fail_msg("zero flush") : 0;
    }

    slice_in_t *in = (slice_in_t *)sys_mmap(sizeof(slice_in_t));
    if (!in) return fail_msg("mmap in");
    int rc = -1;
    if (slice_init(in, pfd, dstart + doff, dlen, has_dhash) < 0) { fail_msg("slice_init"); goto out; }

    if (type == 0) {
        /* REPLACE */
        uint8_t buf[32768];
        uint64_t rem = dlen;
        while (rem > 0) {
            size_t take = rem > sizeof(buf) ? sizeof(buf) : (size_t)rem;
            if (slice_read(in, buf, take) < 0 || sink_write(&sink, buf, take) < 0) { fail_msg("raw rw"); goto out; }
            rem -= take;
        }
        rc = 0;
    } else if (type == 1) {
        rc = bzip2_decode_stream(in, &sink);
        if (rc < 0) fail_msg("bz stream");
    } else if (type == 8) {
        rc = xz_decode_stream(in, &sink);
    } else {
        prints(2, "payload_tool: unsupported op type ");
        print_u64(2, type);
        prints(2, "\n");
        goto out;
    }

    if (rc == 0 && sink_flush(&sink) < 0) { fail_msg("end flush"); rc = -1; }
    if (rc == 0 && has_dhash) {
        while (in->pos < in->len) {
            if (slice_refill(in) <= 0) { rc = -1; break; }
        }
        if (rc == 0) {
            uint8_t digest[32];
            sha256_final(&in->sha, digest);
            if (memcmp(digest, dhash, 32) != 0) {
                prints(2, "payload_tool: op SHA-256 mismatch\n");
                rc = -1;
            }
        }
    }

out:
    sys_munmap(in, sizeof(slice_in_t));
    return rc;
}

static int cmd_list(const char *path) {
    int pfd; uint8_t *man; size_t msz; uint64_t dstart;
    if (open_payload(path, &pfd, &man, &msz, &dstart) < 0) return 1;

    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(man, msz, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn != 13 || wt != 2) continue;
        char pname[128] = {0};
        uint64_t psz = 0, nops = 0;
        size_t poff = 0;
        uint32_t pfn, pwt; uint64_t pv; const uint8_t *pbp; size_t pbl;
        while (pb_next(bp, bl, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
            if (pfn == 1 && pwt == 2) {
                size_t cl = pbl < sizeof(pname) - 1 ? pbl : sizeof(pname) - 1;
                memcpy(pname, pbp, cl); pname[cl] = 0;
            } else if (pfn == 7 && pwt == 2) {
                uint8_t dummy[32]; int dh = 0;
                parse_part_info(pbp, pbl, &psz, dummy, &dh);
            } else if (pfn == 8 && pwt == 2) {
                nops++;
            }
        }
        if (pname[0]) {
            prints(1, pname); prints(1, "\t");
            print_u64(1, psz); prints(1, "\t");
            print_u64(1, nops); prints(1, "\n");
        }
    }
    sys_munmap(man, (msz + 4095U) & ~4095U);
    sys_close(pfd);
    return 0;
}

/* info: one-line manifest summary for scripts/logs (block_size, counts). */
static int cmd_info(const char *path) {
    int pfd; uint8_t *man; size_t msz; uint64_t dstart;
    if (open_payload(path, &pfd, &man, &msz, &dstart) < 0) return 1;
    int64_t fsz = sys_lseek(pfd, 0, SEEK_END);
    uint64_t bsize = 4096, npart = 0, nops = 0, total = 0;
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(man, msz, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 3 && wt == 0 && v > 0) bsize = v;
        else if (fn == 13 && wt == 2) {
            npart++;
            size_t poff = 0; uint64_t psz = 0;
            uint32_t pfn, pwt; uint64_t pv; const uint8_t *pbp; size_t pbl;
            while (pb_next(bp, bl, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
                if (pfn == 7 && pwt == 2) { uint8_t d[32]; int dh = 0; parse_part_info(pbp, pbl, &psz, d, &dh); }
                else if (pfn == 8 && pwt == 2) nops++;
            }
            total += psz;
        }
    }
    prints(1, "block_size="); print_u64(1, bsize);
    prints(1, " manifest_size="); print_u64(1, msz);
    prints(1, " data_start="); print_u64(1, dstart);
    prints(1, " file_size="); print_u64(1, fsz > 0 ? (uint64_t)fsz : 0);
    prints(1, " partitions="); print_u64(1, npart);
    prints(1, " ops="); print_u64(1, nops);
    prints(1, " total_bytes="); print_u64(1, total); prints(1, "\n");
    sys_munmap(man, (msz + 4095U) & ~4095U); sys_close(pfd);
    return npart ? 0 : 1;
}

/* check: validate manifest without writing anything.
 * For every partition: op types known, data ranges inside the file,
 * extent blocks cover exactly the declared partition size. */
static int cmd_check(const char *path) {
    int pfd; uint8_t *man; size_t msz; uint64_t dstart;
    if (open_payload(path, &pfd, &man, &msz, &dstart) < 0) return 1;
    int64_t fsz_s = sys_lseek(pfd, 0, SEEK_END);
    uint64_t fsz = fsz_s > 0 ? (uint64_t)fsz_s : 0;
    uint64_t bsize = 4096; int fails = 0; uint64_t npart = 0, nops = 0;
    size_t off = 0; uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(man, msz, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 3 && wt == 0 && v > 0) { bsize = v; continue; }
        if (fn != 13 || wt != 2) continue;
        npart++;
        char pname[64] = {0}; uint64_t psz = 0, pblocks = 0; uint64_t pops = 0;
        size_t poff = 0; uint32_t pfn, pwt; uint64_t pv; const uint8_t *pbp; size_t pbl;
        while (pb_next(bp, bl, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
            if (pfn == 1 && pwt == 2) { size_t cl = pbl < sizeof(pname)-1 ? pbl : sizeof(pname)-1; memcpy(pname, pbp, cl); pname[cl]=0; }
            else if (pfn == 7 && pwt == 2) { uint8_t d[32]; int dh = 0; parse_part_info(pbp, pbl, &psz, d, &dh); }
            else if (pfn == 8 && pwt == 2) {
                pops++; nops++;
                uint64_t type = 999, doff = 0, dlen = 0; int bad_ext = 0;
                size_t ooff = 0; uint32_t ofn, owt; uint64_t ov; const uint8_t *obp; size_t obl;
                while (pb_next(pbp, pbl, &ooff, &ofn, &owt, &ov, &obp, &obl) > 0) {
                    if (ofn == 1 && owt == 0) type = ov;
                    else if (ofn == 2 && owt == 0) doff = ov;
                    else if (ofn == 3 && owt == 0) dlen = ov;
                    else if (ofn == 6 && owt == 2) { extent_t e; if (parse_extent(obp, obl, &e) < 0) bad_ext = 1; else pblocks += e.num_blocks; }
                }
                if (!(type == 0 || type == 1 || type == 6 || type == 7 || type == 8)) { prints(2, "check: "); prints(2, pname); prints(2, " unsupported op type "); print_u64(2, type); prints(2, "\n"); fails++; }
                if (bad_ext) { prints(2, "check: "); prints(2, pname); prints(2, " bad extent\n"); fails++; }
                if (type != 6 && fsz && dstart + doff + dlen > fsz) { prints(2, "check: "); prints(2, pname); prints(2, " op data past EOF\n"); fails++; }
            }
        }
        if (psz && bsize && pblocks * bsize != psz) { prints(2, "check: "); prints(2, pname); prints(2, " extent bytes "); print_u64(2, pblocks*bsize); prints(2, " != size "); print_u64(2, psz); prints(2, "\n"); fails++; }
        prints(1, "ok "); prints(1, pname[0]?pname:"?"); prints(1, " size="); print_u64(1, psz); prints(1, " ops="); print_u64(1, pops); prints(1, "\n");
    }
    prints(1, "check: "); print_u64(1, npart); prints(1, " partitions, "); print_u64(1, nops); prints(1, " ops, "); print_u64(1, (uint64_t)fails); prints(1, " failures\n");
    sys_munmap(man, (msz + 4095U) & ~4095U); sys_close(pfd);
    return fails || !npart ? 1 : 0;
}

static int read_at(int fd, uint64_t off, void *buf, size_t n) {
    if (sys_lseek(fd, (int64_t)off, SEEK_SET) < 0) return -1;
    return xread_fd(fd, buf, n) == (int64_t)n ? 0 : -1;
}

static int name_matches(const char *nm, size_t nlen, const char *entry) {
    size_t el = xstrlen(entry);
    if (nlen == el && memcmp(nm, entry, el) == 0) return 1;
    if (nlen > el && nm[nlen - el - 1] == '/' && memcmp(nm + nlen - el, entry, el) == 0) return 1;
    return 0;
}

/* Find where a stored entry's data starts inside a ZIP. */
static int zip_entry_offset(const char *zpath, const char *entry, uint64_t *out_off) {
    int fd = sys_open(zpath, O_RDONLY, 0);
    if (fd < 0) return fail_msg("cannot open archive");
    int64_t fsz = sys_lseek(fd, 0, SEEK_END);
    if (fsz < 22) { prints(2, "payload_tool: archive too small\n"); sys_close(fd); return 1; }

    uint64_t tail = (uint64_t)fsz > 65557ULL ? 65557ULL : (uint64_t)fsz;
    uint8_t *buf = (uint8_t *)sys_mmap(65557);
    if (!buf) { prints(2, "payload_tool: mmap failed\n"); sys_close(fd); return 1; }
    if (read_at(fd, (uint64_t)fsz - tail, buf, (size_t)tail) < 0) {
        prints(2, "payload_tool: cannot read archive tail\n"); sys_munmap(buf, 65557); sys_close(fd); return 1;
    }
    int64_t eo = -1;
    for (int64_t i = (int64_t)tail - 22; i >= 0; i--) {
        if (le32(buf + i) == 0x06054b50U) { eo = i; break; }
    }
    if (eo < 0) {
        prints(2, "payload_tool: ZIP end record not found\n");
        sys_munmap(buf, 65557); sys_close(fd); return 1;
    }
    uint32_t cd_size = le32(buf + eo + 12);
    uint32_t cd_off = le32(buf + eo + 16);
    sys_munmap(buf, 65557);
    if (cd_size == 0 || cd_size == 0xFFFFFFFFU || cd_off == 0xFFFFFFFFU) {
        prints(2, "payload_tool: ZIP64 archive not supported\n");
        sys_close(fd); return 1;
    }

    size_t cd_cap = ((size_t)cd_size + 4095U) & ~(size_t)4095U;
    uint8_t *cd = (uint8_t *)sys_mmap(cd_cap);
    if (!cd) { prints(2, "payload_tool: mmap failed\n"); sys_close(fd); return 1; }
    if (read_at(fd, cd_off, cd, cd_size) < 0) {
        prints(2, "payload_tool: cannot read ZIP index\n");
        sys_munmap(cd, cd_cap); sys_close(fd); return 1;
    }

    size_t p = 0;
    uint32_t local_off = 0xFFFFFFFFU;
    while (p + 46 <= cd_size && le32(cd + p) == 0x02014b50U) {
        uint16_t nl = (uint16_t)(cd[p + 28] | (cd[p + 29] << 8));
        uint16_t xl = (uint16_t)(cd[p + 30] | (cd[p + 31] << 8));
        uint16_t cl = (uint16_t)(cd[p + 32] | (cd[p + 33] << 8));
        uint32_t lo = le32(cd + p + 42);
        if (p + 46 + nl <= cd_size && name_matches((const char *)(cd + p + 46), nl, entry)) {
            local_off = lo;
            break;
        }
        p += 46U + nl + xl + cl;
    }
    sys_munmap(cd, cd_cap);
    if (local_off == 0xFFFFFFFFU) {
        prints(2, "payload_tool: entry not found: "); prints(2, entry); prints(2, "\n");
        sys_close(fd); return 1;
    }

    uint8_t lh[30];
    if (read_at(fd, local_off, lh, 30) < 0 || le32(lh) != 0x04034b50U) {
        prints(2, "payload_tool: bad ZIP local header\n"); sys_close(fd); return 1;
    }
    uint16_t method = (uint16_t)(lh[8] | (lh[9] << 8));
    uint16_t lnl = (uint16_t)(lh[26] | (lh[27] << 8));
    uint16_t lxl = (uint16_t)(lh[28] | (lh[29] << 8));
    if (method != 0) {
        prints(2, "payload_tool: entry is compressed (method ");
        print_u64(2, method); prints(2, "), cannot read in place\n");
        sys_close(fd); return 2;
    }
    uint64_t data_off = (uint64_t)local_off + 30ULL + lnl + lxl;
    uint8_t magic[4];
    if (read_at(fd, data_off, magic, 4) < 0) {
        prints(2, "payload_tool: cannot read entry data\n"); sys_close(fd); return 1;
    }
    if (memcmp(magic, "CrAU", 4) != 0) {
        prints(2, "payload_tool: entry does not start with CrAU\n"); sys_close(fd); return 1;
    }
    sys_close(fd);
    *out_off = data_off;
    return 0;
}

static int cmd_zipbase(const char *zpath, const char *entry) {
    uint64_t off = 0;
    int rc = zip_entry_offset(zpath, entry, &off);
    if (rc != 0) return rc;
    print_u64(1, off); prints(1, "\n");
    return 0;
}

/* ---------------- Parallel extract helpers ---------------- */

typedef struct {
    const uint8_t *op;
    size_t len;
} op_ref_t;

/* True only when every op is an independent full-OTA op: no source hash
 * (field 7) and no source extents/length (fields 9, 10) are present. */
static int ops_parallel_safe(const uint8_t *found, size_t found_len) {
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    int seen = 0;
    while (pb_next(found, found_len, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn != 8 || wt != 2) continue;
        seen++;
        size_t ooff = 0;
        uint32_t ofn, owt; uint64_t ov; const uint8_t *obp; size_t obl;
        int type_ok = 0;
        while (pb_next(bp, bl, &ooff, &ofn, &owt, &ov, &obp, &obl) > 0) {
            if (ofn == 1 && owt == 0) {
                type_ok = (ov == 0 || ov == 1 || ov == 6 || ov == 7 || ov == 8);
            } else if (ofn == 7 || ofn == 9 || ofn == 10) {
                return 0;   /* delta / source dependency */
            }
        }
        if (!type_ok) return 0;
    }
    return seen > 0;
}

static size_t put_str(char *b, size_t cap, size_t i, const char *s) {
    while (*s && i + 1 < cap) b[i++] = *s++;
    return i;
}

static size_t put_u64(char *b, size_t cap, size_t i, uint64_t v) {
    char t[24];
    size_t n = 0;
    if (v == 0) t[n++] = '0';
    while (v) { t[n++] = (char)('0' + (v % 10)); v /= 10; }
    while (n > 0 && i + 1 < cap) b[i++] = t[--n];
    return i;
}

typedef struct {
    int status_fd;
    volatile int lock;
    volatile int pipe_broken;
    volatile int err_logged;
    int started;
    uint32_t last_val;      /* 0..10000 -> 0.0000..1.0000 */
    uint64_t last_emit_ms;
    uint64_t flash_total;
    volatile uint64_t flash_done;
    uint64_t verify_total;
    volatile uint64_t verify_done;
    uint32_t flash_span;    /* 9000 when verify runs, 9900 otherwise */
    uint32_t verify_span;   /* 900 when verify runs, 0 otherwise */
} status_state_t;

static status_state_t *g_status = NULL;

static int status_write_all(int fd, const void *buf, size_t n, int *out_err) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t off = 0;
    while (off < n) {
        int64_t w = sys_write(fd, p + off, n - off);
        if (w == -4) continue;
        if (w <= 0) {
            if (out_err) *out_err = (w < 0) ? (int)(-w) : 0;
            return -1;
        }
        off += (size_t)w;
    }
    return 0;
}

static void status_log_write_fail(status_state_t *st, int err) {
    if (__atomic_exchange_n(&st->err_logged, 1, __ATOMIC_ACQ_REL) == 0) {
        prints(2, "payload_tool: status_fd=");
        print_u64(2, (uint64_t)st->status_fd);
        prints(2, " write failed errno=");
        print_u64(2, (uint64_t)err);
        prints(2, "\n");
    }
}

static void format_set_progress(char *buf, uint32_t val10000) {
    if (val10000 > 10000U) val10000 = 10000U;
    static const char prefix[13] = "set_progress ";
    for (int i = 0; i < 13; i++) buf[i] = prefix[i];
    uint32_t whole = val10000 / 10000U;
    uint32_t frac = val10000 % 10000U;
    buf[13] = (char)('0' + whole);
    buf[14] = '.';
    buf[15] = (char)('0' + ((frac / 1000U) % 10U));
    buf[16] = (char)('0' + ((frac / 100U) % 10U));
    buf[17] = (char)('0' + ((frac / 10U) % 10U));
    buf[18] = (char)('0' + (frac % 10U));
    buf[19] = '\n';
}

static void status_emit_raw(status_state_t *st, uint32_t val, int force) {
    if (!st || st->status_fd < 0 || st->pipe_broken) return;
    while (__atomic_exchange_n(&st->lock, 1, __ATOMIC_ACQUIRE) != 0) sys_sched_yield();
    if (!st->pipe_broken) {
        uint64_t now = uptime_ms();
        int should = 0;
        if (force) {
            if (!st->started || val > st->last_val) should = 1;
        } else if (val > st->last_val) {
            uint32_t diff = val - st->last_val;
            if (diff >= 100U || (diff >= 10U && now - st->last_emit_ms >= 100ULL)) should = 1;
        }
        if (should) {
            char line[20];
            int err = 0;
            format_set_progress(line, val);
            if (status_write_all(st->status_fd, line, sizeof(line), &err) < 0) {
                st->pipe_broken = 1;
                status_log_write_fail(st, err);
            } else {
                st->started = 1;
                st->last_val = val;
                st->last_emit_ms = now;
            }
        }
    }
    __atomic_store_n(&st->lock, 0, __ATOMIC_RELEASE);
}

static void status_init(int fd, uint64_t flash_total, uint64_t verify_total) {
    g_status = NULL;
    if (fd < 0) return;
    sys_ignore_sigpipe();
    status_state_t *st = (status_state_t *)sys_mmap_shared(4096);
    if (!st) return;
    memset(st, 0, sizeof(*st));
    st->status_fd = fd;
    st->flash_total = flash_total ? flash_total : 1ULL;
    st->verify_total = verify_total;
    st->flash_span = verify_total ? 9000U : 9900U;
    st->verify_span = verify_total ? 900U : 0U;
    g_status = st;
    /* Switch TWRP from indeterminate spinner to determinate 0..100% progress. */
    {
        static const char init_cmd[] = "progress 1.0 0\n";
        int err = 0;
        if (status_write_all(st->status_fd, init_cmd, sizeof(init_cmd) - 1, &err) < 0) {
            st->pipe_broken = 1;
            status_log_write_fail(st, err);
        }
    }
}

static void status_step_flash(void) {
    status_state_t *st = g_status;
    if (!st || st->pipe_broken) return;
    uint64_t done = __atomic_add_fetch(&st->flash_done, 1ULL, __ATOMIC_RELAXED);
    uint64_t tot = st->flash_total;
    uint32_t val = (done >= tot) ? st->flash_span
                                 : (uint32_t)((done * (uint64_t)st->flash_span) / tot);
    status_emit_raw(st, val, 0);
}

static void status_step_verify(uint64_t bytes) {
    status_state_t *st = g_status;
    if (!st || st->pipe_broken || bytes == 0) return;
    uint64_t done = __atomic_add_fetch(&st->verify_done, bytes, __ATOMIC_RELAXED);
    uint64_t tot = st->verify_total;
    uint32_t v = 0;
    if (tot > 0) {
        v = (done >= tot) ? st->verify_span
                          : (uint32_t)((done * (uint64_t)st->verify_span) / tot);
    }
    status_emit_raw(st, st->flash_span + v, 0);
}

static void status_destroy(void) {
    status_state_t *st = g_status;
    if (!st) return;
    g_status = NULL;
    sys_munmap(st, 4096);
}

static void status_finish(void) {
    status_state_t *st = g_status;
    if (!st) return;
    status_emit_raw(st, 10000U, 1);
    status_destroy();
}

/* Progress goes out as one write() per line: no interleaved partial prints. */
static void print_progress(int worker, int njobs, uint32_t done, uint32_t nops) {
    char b[128];
    size_t p = 0;
    p = put_str(b, sizeof(b), p, "  progress: ");
    if (njobs > 1) {
        p = put_str(b, sizeof(b), p, "w");
        p = put_u64(b, sizeof(b), p, (uint64_t)worker);
        p = put_str(b, sizeof(b), p, " ");
    }
    p = put_u64(b, sizeof(b), p, (uint64_t)done);
    p = put_str(b, sizeof(b), p, "/");
    p = put_u64(b, sizeof(b), p, (uint64_t)nops);
    p = put_str(b, sizeof(b), p, "\n");
    xwrite_fd(1, b, p);
}

/* Run every op where index % njobs == worker.  Returns -1 on the first error. */
static int run_ops(int pfd, uint64_t dstart, uint64_t bsize, uint64_t part_sz,
                   int out_fd, const op_ref_t *ops, uint32_t nops,
                   int worker, int njobs) {
    uint32_t done = 0;
    for (uint32_t i = 0; i < nops; i++) {
        if (njobs > 1 && (int)(i % (uint32_t)njobs) != worker) continue;
        if (run_op(pfd, dstart, bsize, part_sz, out_fd, ops[i].op, ops[i].len) < 0) return -1;
        done++;
        status_step_flash();
        if (done % 16 == 0) {
            sys_fdatasync(out_fd);
            sys_fadvise_dontneed(out_fd, 0, 0);
            sys_fadvise_dontneed(pfd, 0, 0);
        }
        if (nops > 32 && (done % 32 == 0 || (njobs == 1 && done == nops))) {
            print_progress(worker, njobs, done, nops);
        }
    }
    sys_fdatasync(out_fd);
    sys_fadvise_dontneed(out_fd, 0, 0);
    sys_fadvise_dontneed(pfd, 0, 0);
    return 0;
}

static int cmd_extract(const char *ppath, const char *target, const char *opath, int jobs) {
    char clean[128];
    size_t tlen = xstrlen(target);
    if (tlen == 0 || tlen >= sizeof(clean)) return 1;
    memcpy(clean, target, tlen + 1);
    if (tlen > 4 && xstrcmp(clean + tlen - 4, ".img") == 0) clean[tlen - 4] = 0;

    int pfd; uint8_t *man; size_t msz; uint64_t dstart;
    if (open_payload(ppath, &pfd, &man, &msz, &dstart) < 0) return 1;

    uint64_t bsize = 4096;
    const uint8_t *found = NULL;
    size_t found_len = 0;
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(man, msz, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 3 && wt == 0 && v > 0) bsize = v;
        else if (fn == 13 && wt == 2) {
            size_t poff = 0;
            uint32_t pfn, pwt; uint64_t pv; const uint8_t *pbp; size_t pbl;
            while (pb_next(bp, bl, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
                if (pfn == 1 && pwt == 2 && pbl == xstrlen(clean) &&
                    memcmp(pbp, clean, pbl) == 0) {
                    found = bp; found_len = bl; break;
                }
            }
            if (found) break;
        }
    }
    if (!found) {
        prints(2, "payload_tool: partition not found: "); prints(2, clean); prints(2, "\n");
        sys_munmap(man, (msz + 4095U) & ~4095U); sys_close(pfd);
        return 1;
    }

    uint64_t part_sz = 0, total_ops = 0;
    uint8_t exp_hash[32]; int has_hash = 0;
    size_t poff = 0;
    uint32_t pfn, pwt; uint64_t pv; const uint8_t *pbp; size_t pbl;
    while (pb_next(found, found_len, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
        if (pfn == 7 && pwt == 2) parse_part_info(pbp, pbl, &part_sz, exp_hash, &has_hash);
        else if (pfn == 8 && pwt == 2) total_ops++;
    }

    prints(1, "Extracting "); prints(1, clean); prints(1, " (");
    print_u64(1, part_sz >> 20); prints(1, " MiB, ");
    print_u64(1, total_ops); prints(1, " ops)...\n");

    int direct = (starts_with(opath, "/dev/block/") && opath[11] != 0) ||
                 (g_root[0] && starts_with(opath, g_root));
    int out_fd = direct ? sys_open(opath, O_RDWR, 0)
                        : sys_open(opath, O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (out_fd < 0) {
        prints(2, direct ? "payload_tool: cannot open target block device\n"
                         : "payload_tool: cannot create output\n");
        sys_munmap(man, (msz + 4095U) & ~4095U); sys_close(pfd);
        return 1;
    }

    int rc = 0;
    if (jobs < 1) jobs = 1;
    if (jobs > MAX_JOBS) jobs = MAX_JOBS;
    if (total_ops < 4) jobs = 1;
    if (jobs > 1 && !ops_parallel_safe(found, found_len)) jobs = 1;

    /* Regular files: set the final size first, so parallel pwrite64 calls
       to non-overlapping extents never race on EOF growth. */
    if (!direct && part_sz > 0) {
        if (sys_ftruncate(out_fd, (int64_t)part_sz) < 0) rc = 1;
    }

    op_ref_t *ops = NULL;
    uint32_t nops = 0;
    size_t ops_cap = 0;
    if (rc == 0 && total_ops > 0) {
        ops_cap = ((size_t)total_ops * sizeof(op_ref_t) + 4095U) & ~(size_t)4095U;
        ops = (op_ref_t *)sys_mmap(ops_cap);
        if (!ops) { prints(2, "payload_tool: mmap ops\n"); rc = 1; }
    }
    if (rc == 0 && ops) {
        poff = 0;
        while (pb_next(found, found_len, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
            if (pfn == 8 && pwt == 2 && nops < (uint32_t)total_ops) {
                ops[nops].op = pbp;
                ops[nops].len = pbl;
                nops++;
            }
        }
    }

    uint64_t sink_part = part_sz ? part_sz : ~0ULL;

    if (rc == 0 && nops > 0 && jobs <= 1) {
        if (run_ops(pfd, dstart, bsize, sink_part, out_fd, ops, nops, 0, 1) < 0) {
            prints(2, "payload_tool: op decode failed\n");
            rc = 1;
        }
    } else if (rc == 0 && nops > 0) {
        prints(1, "  parallel: "); print_u64(1, (uint64_t)jobs);
        prints(1, " workers, "); print_u64(1, (uint64_t)nops); prints(1, " ops\n");
        int pids[MAX_JOBS];
        int spawned = 0;
        for (int w = 0; w < jobs; w++) {
            int64_t pid = sys_clone(SIGCHLD, NULL);
            if (pid == 0) {
                int bad = run_ops(pfd, dstart, bsize, sink_part, out_fd,
                                  ops, nops, w, jobs) < 0;
                sys_exit_group(bad ? 1 : 0);
            }
            if (pid < 0) {
                prints(2, "payload_tool: clone failed\n");
                rc = 1;
                break;
            }
            pids[spawned++] = (int)pid;
        }
        for (int i = 0; i < spawned; i++) {
            int st = 0;
            int64_t r;
            do { r = sys_wait4(pids[i], &st, 0); } while (r == -4);
            if (r < 0) { rc = 1; continue; }
            if ((st & 0x7f) != 0 || ((st >> 8) & 0xff) != 0) rc = 1;
        }
        if (rc == 0) {
            prints(1, "  done: "); print_u64(1, (uint64_t)nops); prints(1, " ops\n");
        } else {
            prints(2, "payload_tool: worker failed\n");
        }
    }
    if (ops) sys_munmap(ops, ops_cap);
    /* On a block device the extents were already checked op by op; reading
       3 GiB back only makes the flash slow. */
    if (!direct && rc == 0 && has_hash && part_sz > 0) {
        sha256_ctx_t sha; sha256_init(&sha);
        if (sys_lseek(out_fd, 0, SEEK_SET) < 0) rc = 1;
        uint8_t vbuf[32768];
        uint64_t rem = part_sz;
        while (rc == 0 && rem > 0) {
            size_t want = rem > sizeof(vbuf) ? sizeof(vbuf) : (size_t)rem;
            int64_t r = xread_fd(out_fd, vbuf, want);
            if (r <= 0) { rc = 1; break; }
            sha256_update(&sha, vbuf, (size_t)r);
            rem -= (uint64_t)r;
        }
        if (rc == 0) {
            uint8_t got[32]; sha256_final(&sha, got);
            if (memcmp(got, exp_hash, 32) != 0) {
                prints(2, "payload_tool: final SHA-256 verification failed!\n");
                rc = 1;
            }
        }
    }

    sys_fdatasync(out_fd);
    sys_fadvise_dontneed(out_fd, 0, 0);
    sys_close(out_fd);
    sys_munmap(man, (msz + 4095U) & ~4095U);
    sys_fadvise_dontneed(pfd, 0, 0);
    sys_close(pfd);
    return rc;
}

/* ---------------- A/B slot control + direct block-device flashing ---------------- */

#define SYS_sync   81
#define SYS_execve 221

static uint64_t parse_u64(const char *s);

#define FLASH_JOBS 6
#define MAX_FLASH_PARTS 32
#define MAX_EXTENTS_OUT 16

typedef struct {
    uint32_t n;
    uint64_t start[MAX_EXTENTS_OUT];
    uint64_t sectors[MAX_EXTENTS_OUT];
    uint64_t total;
} ext_list_t;

typedef struct {
    char name[64];
    uint64_t size;
    uint64_t ops;
    uint8_t hash[32];
    int has_hash;
    int full;
} flash_part_t;

static void sync_all(void) {
#ifdef __ANDROID_BUILD__
    sync();
#else
    sc6(SYS_sync, 0, 0, 0, 0, 0, 0);
#endif
}

static int64_t sys_execve(const char *path, char *const argv[], char *const envp[]) {
#ifdef __ANDROID_BUILD__
    int r = execve(path, argv, envp);
    return r < 0 ? -errno : r;
#else
    return sc6(SYS_execve, (int64_t)path, (int64_t)argv, (int64_t)envp, 0, 0, 0);
#endif
}

/* Run a program without a shell and wait for it.  Returns its exit code. */
static int run_prog(char *const argv[], char *const envp[]) {
    int64_t pid = sys_clone(SIGCHLD, NULL);
    if (pid == 0) {
        sys_execve(argv[0], argv, envp);
        sys_exit(127);
    }
    if (pid < 0) return -1;
    int st = 0;
    int64_t r;
    do { r = sys_wait4(pid, &st, 0); } while (r == -4);
    if (r < 0) return -1;
    if ((st & 0x7f) != 0) return -1;
    return (st >> 8) & 0xff;
}

static int starts_with(const char *s, const char *p) {
    while (*p) { if (*s != *p) return 0; s++; p++; }
    return 1;
}

static int ends_with(const char *s, const char *p) {
    size_t l = xstrlen(s), m = xstrlen(p);
    return l >= m && memcmp(s + l - m, p, m) == 0;
}

static void path_join(char *out, size_t cap, const char *a, const char *b) {
    size_t i = 0;
    while (a[i] && i + 1 < cap) { out[i] = a[i]; i++; }
    size_t j = 0;
    while (b[j] && i + 1 < cap) out[i++] = b[j++];
    out[i] = 0;
}

static void u64_to_str(char *out, uint64_t v) {
    char t[24];
    int n = 0, i = 0;
    if (v == 0) { out[0] = '0'; out[1] = 0; return; }
    while (v) { t[n++] = (char)('0' + (v % 10)); v /= 10; }
    while (n) out[i++] = t[--n];
    out[i] = 0;
}

/* Size of a file or block device. */
static int dev_bytes(const char *p, uint64_t *out) {
    int fd = sys_open(p, O_RDONLY, 0);
    if (fd < 0) return -1;
    int64_t r = sys_lseek(fd, 0, SEEK_END);
    sys_close(fd);
    if (r < 0) return -1;
    *out = (uint64_t)r;
    return 0;
}

/* Monotonic milliseconds via clock_gettime, with /proc/uptime fallback. */
static uint64_t uptime_ms(void) {
#ifdef __ANDROID_BUILD__
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) == 0) {
        return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
    }
#else
    struct { int64_t tv_sec; int64_t tv_nsec; } ts;
    if (sc6(SYS_clock_gettime, 1 /* CLOCK_MONOTONIC */, (int64_t)&ts, 0, 0, 0, 0) == 0) {
        return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000LL);
    }
#endif
    int fd = sys_open("/proc/uptime", O_RDONLY, 0);
    if (fd < 0) return 0;
    char b[64];
    int64_t n = xread_fd(fd, b, sizeof(b) - 1);
    sys_close(fd);
    if (n <= 0) return 0;
    b[n] = 0;
    uint64_t s = 0, frac = 0, div = 1;
    int i = 0;
    while (b[i] >= '0' && b[i] <= '9') { s = s * 10U + (uint64_t)(b[i] - '0'); i++; }
    if (b[i] == '.') {
        i++;
        while (b[i] >= '0' && b[i] <= '9' && div < 1000) {
            frac = frac * 10U + (uint64_t)(b[i] - '0'); div *= 10U; i++;
        }
        while (div < 1000) { frac *= 10U; div *= 10U; }
    }
    return s * 1000ULL + frac;
}

/* The slot this recovery booted from, read from the kernel command line. */
static int active_slot(void) {
    char cmdline_path[512];
    resolve_path(cmdline_path, sizeof(cmdline_path), "/proc/cmdline");
    int fd = sys_open(cmdline_path, O_RDONLY, 0);
    if (fd < 0) return 0;
    char b[8192];
    int64_t n = xread_fd(fd, b, sizeof(b) - 1);
    sys_close(fd);
    if (n <= 0) return 0;
    b[n] = 0;
    const char *k = "androidboot.slot_suffix=";
    size_t kl = xstrlen(k);
    for (int64_t i = 0; i + (int64_t)kl + 1 < n; i++) {
        if (memcmp(b + i, k, kl) == 0) {
            if (b[i + (int64_t)kl] == '_' && b[i + (int64_t)kl + 1] == 'b') return 1;
            return 0;
        }
    }
    return 0;
}

/* True when dev is the device field of a /proc/mounts line. */
static int is_mounted_dev(const char *dev) {
    char mounts_path[512];
    resolve_path(mounts_path, sizeof(mounts_path), "/proc/mounts");
    int fd = sys_open(mounts_path, O_RDONLY, 0);
    if (fd < 0) return 0;
    uint8_t buf[32768];
    int64_t n = xread_fd(fd, buf, sizeof(buf) - 1);
    sys_close(fd);
    if (n <= 0) return 0;
    buf[n] = 0;
    size_t dl = xstrlen(dev);
    for (int64_t i = 0; i + (int64_t)dl <= n; i++) {
        if (memcmp(buf + i, dev, dl) == 0 && (i == 0 || buf[i - 1] == '\n')) return 1;
    }
    return 0;
}

/* Read one partition's extents from a liblp metadata slot of super. */
static int super_lookup(int mslot, const char *name, ext_list_t *out) {
    char super_path[512];
    resolve_path(super_path, sizeof(super_path), "/dev/block/by-name/super");
    int fd = sys_open(super_path, O_RDONLY, 0);
    if (fd < 0) return -1;
    uint8_t geo[4096];
    if (xpread_fd(fd, geo, sizeof(geo), 4096) != (int64_t)sizeof(geo) ||
        le32(geo) != 0x616c4467U) {
        sys_close(fd);
        return -1;
    }
    uint64_t msz = le32(geo + 40);
    uint32_t nslots = le32(geo + 44);
    if (msz < 4096 || msz > (32ULL << 20) || nslots < 1 || (uint32_t)mslot >= nslots) {
        sys_close(fd);
        return -1;
    }
    uint64_t off = 12288ULL + msz * (uint64_t)mslot;
    uint8_t hdr[4096];
    if (xpread_fd(fd, hdr, sizeof(hdr), off) != (int64_t)sizeof(hdr) ||
        le32(hdr) != 0x414c5030U) {
        sys_close(fd);
        return -1;
    }
    uint32_t hsz = le32(hdr + 8), tsz = le32(hdr + 44);
    if (hsz > 4096 || tsz == 0 || tsz > (4U << 20)) { sys_close(fd); return -1; }
    size_t cap = ((size_t)hsz + tsz + 4095U) & ~(size_t)4095U;
    uint8_t *b = (uint8_t *)sys_mmap(cap);
    if (!b) { sys_close(fd); return -1; }
    int rc = -1;
    if (xpread_fd(fd, b, (size_t)hsz + tsz, off) != (int64_t)(hsz + tsz)) goto out;
    {
        uint32_t poff = le32(b + 80), pnum = le32(b + 84), pes = le32(b + 88);
        uint32_t eoff = le32(b + 92), ecnt = le32(b + 96), ees = le32(b + 100);
        if (pes < 52 || ees < 24) goto out;
        if (poff + (uint64_t)pnum * pes > tsz || eoff + (uint64_t)ecnt * ees > tsz) goto out;
        size_t nl = xstrlen(name);
        for (uint32_t i = 0; i < pnum; i++) {
            const uint8_t *p = b + hsz + poff + (size_t)i * pes;
            size_t k = 0;
            while (k < 36 && p[k]) k++;
            if (k != nl || memcmp(p, name, nl) != 0) continue;
            uint32_t first = le32(p + 40), num = le32(p + 44);
            if (num > MAX_EXTENTS_OUT || first + num > ecnt) goto out;
            out->n = num;
            out->total = 0;
            for (uint32_t j = 0; j < num; j++) {
                const uint8_t *e = b + hsz + eoff + (size_t)(first + j) * ees;
                if (le32(e + 8) != 0) goto out;            /* LINEAR only */
                out->sectors[j] = le64(e);
                out->start[j] = le64(e + 12);
                out->total += out->sectors[j];
            }
            rc = 0;
            break;
        }
    }
out:
    sys_munmap(b, cap);
    sys_close(fd);
    return rc;
}

/* Map a logical partition with dm-linear through partdmctl. */
static int dm_map(const char *name, const ext_list_t *ex) {
    char specs[MAX_EXTENTS_OUT][128];
    char *argv[MAX_EXTENTS_OUT + 6];
    int n = 0;
    argv[n++] = (char *)"/system/bin/partdmctl";
    argv[n++] = (char *)"map";
    argv[n++] = (char *)name;
    argv[n++] = (char *)"rw";
    for (uint32_t i = 0; i < ex->n && i < MAX_EXTENTS_OUT; i++) {
        const char *pre = "/dev/block/by-name/super:";
        size_t k = 0;
        while (pre[k]) { specs[i][k] = pre[k]; k++; }   /* fits 128 */
        k = put_u64(specs[i], sizeof(specs[i]), k, ex->start[i]);
        specs[i][k++] = ':';
        k = put_u64(specs[i], sizeof(specs[i]), k, ex->sectors[i]);
        specs[i][k] = 0;
        argv[n++] = specs[i];
    }
    argv[n] = NULL;
    {
        char *rm[] = { (char *)"/system/bin/partdmctl", (char *)"remove", (char *)name, NULL };
        run_prog(rm, NULL);
    }
    return run_prog(argv, NULL);
}

/* MTK UFS boot-region select (boot_control_definition HAL does this too).
 * /dev/block/sda and /dev/block/sdb are the two 4 MiB UFS boot LUNs. */
#define UFS_IOCTL_QUERY 0x5388
#define UPIU_QUERY_OPCODE_READ_ATTR  0x3
#define UPIU_QUERY_OPCODE_WRITE_ATTR 0x4
#define QUERY_ATTR_IDN_BOOT_LUN_EN   0x00

struct ufs_ioctl_query_data {
    uint32_t opcode;
    uint8_t idn;
    uint8_t idx;
    uint16_t buf_byte;
    uint8_t *buf_ptr;
};

static int ufs_boot_lun(int want) {
    int fd = sys_open("/dev/block/sdc", O_RDWR, 0);
    if (fd < 0) { prints(2, "  slot: cannot open /dev/block/sdc\n"); return -1; }
    struct ufs_ioctl_query_data q;
    uint8_t v = 0;
    int rc = -1, cur = -1;
    q.opcode = UPIU_QUERY_OPCODE_READ_ATTR;
    q.idn = QUERY_ATTR_IDN_BOOT_LUN_EN;
    q.idx = 0;
    q.buf_byte = 1;
    q.buf_ptr = &v;
    if (sc6(29, fd, (int64_t)UFS_IOCTL_QUERY, (int64_t)&q, 0, 0, 0) == 0) {
        cur = v;
        if (v == (uint8_t)want) {
            rc = 0;
        } else {
            v = (uint8_t)want;
            q.opcode = UPIU_QUERY_OPCODE_WRITE_ATTR;
            if (sc6(29, fd, (int64_t)UFS_IOCTL_QUERY, (int64_t)&q, 0, 0, 0) == 0) {
                uint8_t got = 0;
                q.opcode = UPIU_QUERY_OPCODE_READ_ATTR;
                q.buf_ptr = &got;
                if (sc6(29, fd, (int64_t)UFS_IOCTL_QUERY, (int64_t)&q, 0, 0, 0) == 0 &&
                    got == (uint8_t)want) {
                    rc = 0;
                }
            }
        }
    }
    sys_close(fd);
    if (cur >= 0) {
        prints(1, "  slot: UFS boot LUN ");
        print_u64(1, (uint64_t)cur);
        prints(1, " -> ");
        print_u64(1, (uint64_t)want);
        prints(1, rc == 0 ? "\n" : " (write not confirmed)\n");
    }
    return rc;
}

/* Set the A/B boot slot in the misc bootloader_control block. */
static int set_slot_misc(int tslot) {
    char misc_path[512];
    resolve_path(misc_path, sizeof(misc_path), "/dev/block/by-name/misc");
    int fd = sys_open(misc_path, O_RDWR, 0);
    if (fd < 0) { prints(2, "  slot: cannot open misc\n"); return -1; }
    uint8_t bc[32];
    if (xpread_fd(fd, bc, sizeof(bc), 2048) != (int64_t)sizeof(bc)) {
        prints(2, "  slot: cannot read misc\n");
        sys_close(fd);
        return -1;
    }
    if (le32(bc + 4) != 0x42414342U) {
        prints(2, "  slot: no bootloader_control magic in misc, slot not changed\n");
        sys_close(fd);
        return -1;
    }
    if (bc[8] != 1) {
        prints(2, "  slot: unsupported bootloader_control version\n");
        sys_close(fd);
        return -1;
    }
    bc[0] = '_';
    bc[1] = (uint8_t)(tslot ? 'b' : 'a');
    bc[2] = 0;
    bc[3] = 0;
    bc[9] = 0x02;                                    /* nb_slot=2, tries=0, merge=0 */
    bc[10] = 0;
    /* slot_info[i] is 2 bytes: bitfields, then verity/reserved. */
    bc[12 + tslot * 2] = (uint8_t)(0x0f | (7 << 4));          /* priority 15, 7 tries, not successful */
    bc[12 + tslot * 2 + 1] = 0;
    bc[12 + (1 - tslot) * 2] = (uint8_t)(0x0e | 0x80);        /* priority 14, successful */
    bc[12 + (1 - tslot) * 2 + 1] = 0;
    /* struct bootloader_control is 32 bytes: crc32_le sits at offset 28 and
       covers the 28 bytes before it. */
    uint32_t crc = crc32_le(0, bc, 28);
    bc[28] = (uint8_t)(crc & 0xffU);
    bc[29] = (uint8_t)((crc >> 8) & 0xffU);
    bc[30] = (uint8_t)((crc >> 16) & 0xffU);
    bc[31] = (uint8_t)((crc >> 24) & 0xffU);
    int rc = xpwrite_fd(fd, bc, 32, 2048) == 32 ? 0 : -1;
    sync_all();
    sys_close(fd);
    if (rc == 0 && !g_root[0]) rc = ufs_boot_lun(tslot ? 2 : 1);
    return rc;
}

/* One op is flashable in place only when it is a full-OTA op. */
static int op_full_ok(const uint8_t *opb, size_t oplen) {
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    uint64_t type = 999;
    while (pb_next(opb, oplen, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn == 1 && wt == 0) type = v;
        else if (fn == 7 || fn == 9 || fn == 10) return 0;
    }
    return type == 0 || type == 1 || type == 6 || type == 7 || type == 8;
}

static int flash_parse(const char *path, flash_part_t *out, int max, int *count) {
    int pfd; uint8_t *man; size_t msz; uint64_t dstart;
    if (open_payload(path, &pfd, &man, &msz, &dstart) < 0) return -1;
    int n = 0, ok = 1;
    size_t off = 0;
    uint32_t fn, wt; uint64_t v; const uint8_t *bp; size_t bl;
    while (pb_next(man, msz, &off, &fn, &wt, &v, &bp, &bl) > 0) {
        if (fn != 13 || wt != 2) continue;
        if (n >= max) { ok = 0; break; }
        flash_part_t *p = &out[n];
        memset(p, 0, sizeof(*p));
        p->full = 1;
        size_t poff = 0;
        uint32_t pfn, pwt; uint64_t pv; const uint8_t *pbp; size_t pbl;
        while (pb_next(bp, bl, &poff, &pfn, &pwt, &pv, &pbp, &pbl) > 0) {
            if (pfn == 1 && pwt == 2) {
                size_t cl = pbl < sizeof(p->name) - 1 ? pbl : sizeof(p->name) - 1;
                memcpy(p->name, pbp, cl);
                p->name[cl] = 0;
            } else if (pfn == 7 && pwt == 2) {
                parse_part_info(pbp, pbl, &p->size, p->hash, &p->has_hash);
            } else if (pfn == 8 && pwt == 2) {
                p->ops++;
                if (!op_full_ok(pbp, pbl)) p->full = 0;
            }
        }
        if (!p->name[0] || !p->size) { ok = 0; break; }
        n++;
    }
    sys_munmap(man, (msz + 4095U) & ~4095U);
    sys_close(pfd);
    *count = n;
    return ok && n > 0 ? 0 : -1;
}

static void print_hex32(int fd, const uint8_t *h) {
    static const char *H = "0123456789abcdef";
    char b[64];
    for (int i = 0; i < 32; i++) {
        b[i * 2] = H[h[i] >> 4];
        b[i * 2 + 1] = H[h[i] & 15];
    }
    xwrite_fd(fd, b, 64);
}

/* Read a written partition back and compare it to the payload hash. */
static int verify_dev(const char *dev, uint64_t size, const uint8_t want[32]) {
    int fd = sys_open(dev, O_RDONLY, 0);
    if (fd < 0) return -1;
    sha256_ctx_t sha;
    sha256_init(&sha);
    uint8_t buf[65536];
    uint64_t off = 0, rem = size, acc = 0;
    while (rem > 0) {
        size_t take = rem > sizeof(buf) ? sizeof(buf) : (size_t)rem;
        if (xpread_fd(fd, buf, take, off) != (int64_t)take) { sys_close(fd); return -1; }
        sha256_update(&sha, buf, take);
        off += (uint64_t)take;
        rem -= take;
        acc += (uint64_t)take;
        if (acc >= (1ULL << 20)) {
            status_step_verify(acc);
            acc = 0;
        }
    }
    if (acc > 0) status_step_verify(acc);
    sys_close(fd);
    uint8_t got[32];
    sha256_final(&sha, got);
    if (memcmp(got, want, 32) != 0) {
        prints(2, "  hash MISMATCH got ");
        print_hex32(2, got);
        prints(2, " want ");
        print_hex32(2, want);
        prints(2, "\n");
        return -1;
    }
    prints(1, "  hash ok ");
    print_hex32(1, got);
    prints(1, "\n");
    return 0;
}

/* Disable AVB verification on a freshly flashed vbmeta block device by setting
 * HASHTREE_DISABLED|VERIFICATION_DISABLED (flags |= 3) and recomputing the
 * header hash, mirroring vbmeta-flash.sh.  Returns 0 on success. */
static int patch_vbmeta_dev(const char *dev) {
    uint64_t devsz = 0;
    if (dev_bytes(dev, &devsz) < 0 || devsz < 256) return -1;
    int fd = sys_open(dev, O_RDONLY, 0);
    if (fd < 0) return -1;
    uint8_t hdr[256];
    if (xpread_fd(fd, hdr, 256, 0) != 256) { sys_close(fd); return -1; }
    if (hdr[0] != 'A' || hdr[1] != 'V' || hdr[2] != 'B' || hdr[3] != '0') { sys_close(fd); return -1; }
    uint64_t auth_sz = be64(hdr + 12);
    uint64_t aux_sz = be64(hdr + 20);
    uint32_t alg = be32(hdr + 28);
    uint64_t hash_off = be64(hdr + 32);
    uint64_t hash_sz = be64(hdr + 40);
    uint64_t total = 256ULL + auth_sz + aux_sz;
    if (total < 256 || total > devsz || total > (1ULL << 20)) { sys_close(fd); return -1; }
    void *buf = sys_mmap((size_t)total);
    if (!buf) { sys_close(fd); return -1; }
    if (xpread_fd(fd, buf, (size_t)total, 0) != (int64_t)total) {
        sys_munmap(buf, (size_t)total); sys_close(fd); return -1;
    }
    sys_close(fd);
    uint8_t *b = (uint8_t *)buf;
    uint32_t flags = be32(b + 120);
    uint32_t new_flags = flags | 3U;
    /* write big-endian u32 at 120 */
    b[120] = (uint8_t)((new_flags >> 24) & 0xffU);
    b[121] = (uint8_t)((new_flags >> 16) & 0xffU);
    b[122] = (uint8_t)((new_flags >> 8) & 0xffU);
    b[123] = (uint8_t)(new_flags & 0xffU);
    if (alg != 0 && hash_sz >= 32) {
        uint64_t aux_off = 256ULL + auth_sz;
        sha256_ctx_t sha;
        sha256_init(&sha);
        sha256_update(&sha, b, 256);
        sha256_update(&sha, b + aux_off, (size_t)aux_sz);
        uint8_t digest[32];
        sha256_final(&sha, digest);
        uint64_t hash_abs = 256ULL + hash_off;
        if (hash_abs + 32 <= total) memcpy(b + hash_abs, digest, 32);
    }
    int wfd = sys_open(dev, O_RDWR, 0);
    if (wfd < 0) { sys_munmap(buf, (size_t)total); return -1; }
    int rc = (xpwrite_fd(wfd, buf, (size_t)total, 0) == (int64_t)total) ? 0 : -1;
    sync_all();
    sys_close(wfd);
    sys_munmap(buf, (size_t)total);
    if (rc == 0) {
        /* read back flags to confirm */
        int rfd = sys_open(dev, O_RDONLY, 0);
        if (rfd >= 0) {
            uint8_t chk[4];
            if (xpread_fd(rfd, chk, 4, 120) == 4) {
                uint32_t got = be32(chk);
                if (got != new_flags) rc = -1;
            }
            sys_close(rfd);
        }
    }
    return rc;
}

/* Flash every partition of a full payload into one super slot + boot devices.
 * Returns 0 on success, 1 on a write error, 2 when the payload cannot be
 * flashed here (nothing has been written in that case). */
static int parse_nonneg_int(const char *s, int *out) {
    if (!s || s[0] < '0' || s[0] > '9') return -1;
    uint64_t v = 0;
    for (size_t i = 0; s[i]; i++) {
        if (s[i] < '0' || s[i] > '9') return -1;
        v = v * 10U + (uint64_t)(s[i] - '0');
        if (v > 1048576ULL) return -1;
    }
    *out = (int)v;
    return 0;
}

static int cmd_flash(const char *path, int tslot) {
    static flash_part_t parts[MAX_FLASH_PARTS];
    static ext_list_t exts[MAX_FLASH_PARTS];
    char names[MAX_FLASH_PARTS][80];
    char devs[MAX_FLASH_PARTS][512];
    int dynamic[MAX_FLASH_PARTS];
    int np = 0;
    const char *suffix = tslot ? "_b" : "_a";
    uint64_t t0 = uptime_ms();

    prints(1, "payload_tool 1.3: flashing slot ");
    prints(1, suffix);
    prints(1, "\n");

    if (flash_parse(path, parts, MAX_FLASH_PARTS, &np) < 0) {
        prints(2, "payload_tool: manifest not flashable by this tool\n");
        return 2;
    }
    for (int i = 0; i < np; i++) {
        if (!parts[i].full) {
            prints(2, "payload_tool: " ); prints(2, parts[i].name);
            prints(2, " is not a full-OTA partition; refusing\n");
            return 2;
        }
    }

    /* Preflight: resolve each target and prove its size.  Nothing is written
       until every single target has passed. */
    for (int i = 0; i < np; i++) {
        char base_dir[384], phys[448], slotted[512];
        resolve_path(base_dir, sizeof(base_dir), "/dev/block/by-name/");
        path_join(phys, sizeof(phys), base_dir, parts[i].name);
        path_join(slotted, sizeof(slotted), phys, suffix);
        dynamic[i] = 0;
        uint64_t sz = 0;
        if (dev_bytes(slotted, &sz) == 0) {
            if (sz < parts[i].size) {
                prints(2, "payload_tool: "); prints(2, slotted);
                prints(2, " is too small\n");
                return 2;
            }
            size_t l = xstrlen(slotted);
            if (l >= sizeof(devs[i])) return 2;
            memcpy(devs[i], slotted, l + 1);
            memcpy(names[i], parts[i].name, xstrlen(parts[i].name) + 1);
            continue;
        }
        path_join(names[i], sizeof(names[i]), parts[i].name, suffix);
        if (super_lookup(tslot, names[i], &exts[i]) < 0) {
            prints(2, "payload_tool: "); prints(2, names[i]);
            prints(2, " has no super metadata in this slot\n");
            return 2;
        }
        if (exts[i].total * 512ULL < parts[i].size) {
            uint64_t want_mib = (parts[i].size + 1048575ULL) >> 20;
            char mib[24];
            u64_to_str(mib, want_mib);
            char *envp[] = {
                (char *)"PATH=/sbin:/system/bin:/system/xbin",
                (char *)(tslot ? "LP_SLOT=1" : "LP_SLOT=0"),
                NULL
            };
            char *argv[] = {
                (char *)"/system/bin/bash", (char *)"/system/bin/lpmeta",
                (char *)"grow", names[i], mib, NULL
            };
            prints(1, "  resize "); prints(1, names[i]);
            prints(1, " to "); print_u64(1, want_mib); prints(1, " MiB\n");
            if (run_prog(argv, envp) != 0 || super_lookup(tslot, names[i], &exts[i]) < 0) {
                prints(2, "payload_tool: cannot size "); prints(2, names[i]); prints(2, "\n");
                return 2;
            }
        }
        {
            char map_dir[384];
            resolve_path(map_dir, sizeof(map_dir), "/dev/block/mapper/");
            path_join(devs[i], sizeof(devs[i]), map_dir, names[i]);
        }
        dynamic[i] = 1;
    }

    {
        uint64_t total_flash_ops = 0, total_verify_bytes = 0;
        for (int i = 0; i < np; i++) {
            total_flash_ops += parts[i].ops;
            if (parts[i].has_hash) total_verify_bytes += parts[i].size;
        }
        status_init(g_status_fd, total_flash_ops, total_verify_bytes);
        status_emit_raw(g_status, 0U, 1);
    }

    /* Write.  Each partition goes straight into its block device. */
    int fails = 0;
    for (int i = 0; i < np && !fails; i++) {
        if (dynamic[i] && dm_map(names[i], &exts[i]) != 0) {
            prints(2, "payload_tool: cannot map "); prints(2, names[i]); prints(2, "\n");
            fails = 1;
            break;
        }
        uint64_t sz = 0;
        if (dev_bytes(devs[i], &sz) < 0 || sz < parts[i].size) {
            prints(2, "payload_tool: bad target size for "); prints(2, devs[i]); prints(2, "\n");
            fails = 1;
            break;
        }
        if (is_mounted_dev(devs[i])) {
            prints(2, "payload_tool: "); prints(2, devs[i]); prints(2, " is mounted\n");
            fails = 1;
            break;
        }
        prints(1, "  write "); prints(1, parts[i].name);
        prints(1, " ("); print_u64(1, parts[i].size >> 20); prints(1, " MiB, ");
        print_u64(1, parts[i].ops); prints(1, " ops) -> "); prints(1, devs[i]); prints(1, "\n");
        if (cmd_extract(path, parts[i].name, devs[i], FLASH_JOBS) != 0) {
            prints(2, "payload_tool: write failed for "); prints(2, parts[i].name); prints(2, "\n");
            fails = 1;
            break;
        }
    }
    if (fails) { status_destroy(); sync_all(); return 1; }

    sync_all();

    /* Read every partition back and compare it to the payload hash. */
    for (int i = 0; i < np && !fails; i++) {
        if (!parts[i].has_hash) continue;
        prints(1, "  verify "); prints(1, parts[i].name); prints(1, "\n");
        if (verify_dev(devs[i], parts[i].size, parts[i].hash) != 0) fails = 1;
    }
    if (fails) { status_destroy(); prints(2, "payload_tool: verification failed\n"); return 1; }

    /* Disable AVB verification on any vbmeta partition we just flashed. */
    for (int i = 0; i < np; i++) {
        if (xstrcmp(parts[i].name, "vbmeta") == 0 ||
            xstrcmp(parts[i].name, "vbmeta_system") == 0 ||
            xstrcmp(parts[i].name, "vbmeta_vendor") == 0) {
            prints(1, "  disable-verify "); prints(1, parts[i].name); prints(1, "\n");
            if (patch_vbmeta_dev(devs[i]) != 0) { prints(2, "  disable-verify FAILED on "); prints(2, devs[i]); prints(2, "\n"); }
        }
    }

    if (set_slot_misc(tslot) == 0) {
        prints(1, "  slot: next boot uses "); prints(1, suffix); prints(1, "\n");
    } else {
        prints(2, "  slot: misc update skipped\n");
    }

    status_finish();

    {
        uint64_t ms = uptime_ms() - t0;
        prints(1, "  done: "); print_u64(1, np); prints(1, " partitions in ");
        print_u64(1, ms / 1000ULL); prints(1, ".");
        print_u64(1, (ms % 1000ULL) / 100ULL); prints(1, " s\n");
    }
    return 0;
}

/* TWRP's Install button runs /system/bin/update_engine_sideload.  When the
 * package is a full A/B payload we flash it with the parallel writer above.
 * Anything else (adb sideload, network, delta payloads, unexpected files)
 * goes to the stock binary untouched. */
static int sideload_wrapper(int argc, char **argv) {
    const char *ppath = NULL;
    uint64_t offset = 0;
    int sideload = 0;
    for (int i = 1; i < argc; i++) {
        prints(1, "  twrp-arg: "); prints(1, argv[i]); prints(1, "\n");
    }
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (starts_with(a, "--payload=")) {
            a += 10;
            if (starts_with(a, "file://")) a += 7;
            ppath = a;
        } else if (starts_with(a, "--offset=")) {
            offset = parse_u64(a + 9);
        } else if (starts_with(a, "--status_fd=")) {
            int fd = -1;
            if (parse_nonneg_int(a + 12, &fd) == 0) g_status_fd = fd;
        } else if (xstrcmp(a, "--status_fd") == 0 && i + 1 < argc) {
            int fd = -1;
            if (parse_nonneg_int(argv[++i], &fd) == 0) g_status_fd = fd;
        } else if (starts_with(a, "--root=")) {
            g_root = a + 7;
        } else if (xstrcmp(a, "--sideload") == 0 || xstrcmp(a, "--network") == 0) {
            sideload = 1;
        }
    }

    if (!sideload && ppath) {
        uint64_t base = offset;
        if (ends_with(ppath, ".zip")) {
            uint64_t zb = 0;
            if (zip_entry_offset(ppath, "payload.bin", &zb) == 0) base = zb;
        }
        int fd = sys_open(ppath, O_RDONLY, 0);
        if (fd >= 0) {
            uint8_t magic[4];
            int ok = xpread_fd(fd, magic, 4, base) == 4 && memcmp(magic, "CrAU", 4) == 0;
            sys_close(fd);
            if (ok) {
                g_base = base;
                int tslot = 1 - active_slot();
                int rc = cmd_flash(ppath, tslot);
                if (rc == 0) return 0;
                if (rc != 2) return 1;
                prints(2, "payload_tool: falling back to stock update_engine\n");
            }
        }
    }

    {
        char orig_path[512];
        resolve_path(orig_path, sizeof(orig_path), "/system/bin/update_engine_sideload.orig");
        prints(1, "payload_tool: handing over to update_engine_sideload.orig\n");
        sys_execve(orig_path, argv, g_envp);
    }
    prints(2, "payload_tool: cannot exec update_engine_sideload.orig\n");
    return 1;
}

static uint64_t parse_u64(const char *s) {
    uint64_t v = 0;
    if (!s) return 0;
    while (*s >= '0' && *s <= '9') { v = v * 10U + (uint64_t)(*s - '0'); s++; }
    return v;
}

#ifdef __ANDROID_BUILD__
extern char **environ;
#endif

int main(int argc, char **argv) {
#ifdef __ANDROID_BUILD__
    g_envp = environ;
#else
    if (argc >= 0 && argv) g_envp = &argv[argc + 1];
#endif
    /* TWRP runs /system/bin/update_engine_sideload on Install. */
    if (argv && argv[0] && ends_with(argv[0], "update_engine_sideload")) {
        return sideload_wrapper(argc, argv);
    }
    if (argc < 2) {
        prints(2, "Usage: payload_tool list|info|check <payload.bin> [base] | extract [-j N] <payload.bin> <part> <out> [base] | flash <payload|zip> <a|b> [base] | setslot <a|b> | zipbase <archive.zip> [entry] | --version\n");
        return 1;
    }
    if (xstrcmp(argv[1], "--version") == 0 || xstrcmp(argv[1], "-V") == 0) {
        prints(1, "payload_tool 1.3 (camellia)\n"); return 0;
    }
    if (xstrcmp(argv[1], "setslot") == 0) {
        if (argc < 3) { prints(2, "payload_tool: setslot needs a or b\n"); return 1; }
        return set_slot_misc(xstrcmp(argv[2], "b") == 0 ? 1 : 0) == 0 ? 0 : 1;
    }
    if (xstrcmp(argv[1], "flash") == 0) {
        if (argc < 4) {
            prints(2, "payload_tool: flash needs <payload|zip> <a|b> [base]\n");
            return 1;
        }
        if (argc >= 5) g_base = parse_u64(argv[4]);
        return cmd_flash(argv[2], xstrcmp(argv[3], "b") == 0 ? 1 : 0);
    }
    if (xstrcmp(argv[1], "list") == 0) {
        if (argc < 3) { prints(2, "payload_tool: list needs a payload path\n"); return 1; }
        if (argc == 4) g_base = parse_u64(argv[3]);
        return cmd_list(argv[2]);
    }
    if (xstrcmp(argv[1], "info") == 0) {
        if (argc < 3) { prints(2, "payload_tool: info needs a payload path\n"); return 1; }
        if (argc == 4) g_base = parse_u64(argv[3]);
        return cmd_info(argv[2]);
    }
    if (xstrcmp(argv[1], "check") == 0) {
        if (argc < 3) { prints(2, "payload_tool: check needs a payload path\n"); return 1; }
        if (argc == 4) g_base = parse_u64(argv[3]);
        return cmd_check(argv[2]);
    }
    if (xstrcmp(argv[1], "extract") == 0) {
        int i = 2;
        int jobs = DEFAULT_JOBS;
        if (i + 1 < argc && xstrcmp(argv[i], "-j") == 0) {
            jobs = (int)parse_u64(argv[i + 1]);
            if (jobs < 1) jobs = 1;
            if (jobs > MAX_JOBS) jobs = MAX_JOBS;
            i += 2;
        }
        if (argc - i >= 3) {
            if (argc - i >= 4) g_base = parse_u64(argv[i + 3]);
            return cmd_extract(argv[i], argv[i + 1], argv[i + 2], jobs);
        }
    }
    if (xstrcmp(argv[1], "zipbase") == 0) {
        if (argc == 3) return cmd_zipbase(argv[2], "payload.bin");
        if (argc == 4) return cmd_zipbase(argv[2], argv[3]);
    }
    prints(2, "Usage: payload_tool list|info|check <payload.bin> [base] | extract [-j N] <payload.bin> <part> <out> [base] | flash <payload|zip> <a|b> [base] | zipbase <archive.zip> [entry] | --version\n");
    return 1;
}

#ifndef __ANDROID_BUILD__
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
