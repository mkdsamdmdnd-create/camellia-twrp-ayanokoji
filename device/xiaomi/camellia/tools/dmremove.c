/* Minimal static AArch64 helper to remove a device-mapper device via
 * /dev/device-mapper ioctl (used when dmsetup/dmctl is absent in TWRP).
 */
#include <stdint.h>
#ifdef __ANDROID_BUILD__
#include <errno.h>
#include <unistd.h>
#endif

#define AT_FDCWD (-100)
#define O_RDWR 2

#define DM_VERSION_MAJOR 4
#define DM_VERSION_MINOR 0
#define DM_VERSION_PATCHLEVEL 0

#define DM_VERSION_CMD 0xc138fd00U
#define DM_DEV_REMOVE_CMD 0xc138fd04U

#define SYS_ioctl 29
#define SYS_openat 56
#define SYS_close 57
#define SYS_write 64
#define SYS_exit 93

struct dm_ioctl {
    uint32_t version[3];
    uint32_t data_size;
    uint32_t data_start;
    uint32_t target_count;
    int32_t open_count;
    uint32_t flags;
    uint32_t event_nr;
    uint32_t padding;
    uint64_t dev;
    char name[128];
    char uuid[129];
    char data[7];
};

#ifndef __ANDROID_BUILD__
static inline long sys1(long nr, long a0) {
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8) : "memory");
    return x0;
}

static inline long sys3(long nr, long a0, long a1, long a2) {
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x1), "r"(x2), "r"(x8) : "memory");
    return x0;
}

static inline long sys4(long nr, long a0, long a1, long a2, long a3) {
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    register long x3 __asm__("x3") = a3;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x1), "r"(x2), "r"(x3), "r"(x8) : "memory");
    return x0;
}
#else
static inline long sys1(long nr, long a0) {
    long r = syscall(nr, a0);
    return r < 0 ? -errno : r;
}

static inline long sys3(long nr, long a0, long a1, long a2) {
    long r = syscall(nr, a0, a1, a2);
    return r < 0 ? -errno : r;
}

static inline long sys4(long nr, long a0, long a1, long a2, long a3) {
    long r = syscall(nr, a0, a1, a2, a3);
    return r < 0 ? -errno : r;
}
#endif

static void write_all_fd(int fd, const char *s, long n) {
    long off = 0;
    while (off < n) {
        long w = sys3(SYS_write, fd, (long)(s + off), n - off);
        if (w == -4) continue;
        if (w <= 0) break;
        off += w;
    }
}

static void write_str(int fd, const char *s) {
    long n = 0;
    while (s[n]) n++;
    if (n > 0) write_all_fd(fd, s, n);
}

static void write_uint(int fd, uint32_t v) {
    char buf[16];
    int i = 0;
    if (v == 0) {
        buf[i++] = '0';
    } else {
        char tmp[16];
        int j = 0;
        while (v > 0) {
            tmp[j++] = (char)('0' + (v % 10));
            v /= 10;
        }
        while (j > 0) buf[i++] = tmp[--j];
    }
    write_all_fd(fd, buf, i);
}

static int str_eq(const char *a, const char *b) {
    while (*a && *b) {
        if (*a != *b) return 0;
        a++;
        b++;
    }
    return *a == *b;
}

int dm_main(long argc, char **argv) {
    if (argc < 2 || !argv[1][0]) {
        write_str(2, "usage: dmremove <name|--version>\n");
        return 2;
    }

    int check_only = str_eq(argv[1], "--version");
    long fd = sys4(SYS_openat, AT_FDCWD, (long)"/dev/device-mapper", O_RDWR, 0);
    if (fd < 0) {
        write_str(2, "dmremove: open /dev/device-mapper failed errno=");
        write_uint(2, (uint32_t)(-fd));
        write_str(2, "\n");
        return (int)(-fd);
    }

    struct dm_ioctl dmi;
    uint8_t *p = (uint8_t *)&dmi;
    for (unsigned i = 0; i < sizeof(dmi); i++) p[i] = 0;

    dmi.version[0] = DM_VERSION_MAJOR;
    dmi.version[1] = DM_VERSION_MINOR;
    dmi.version[2] = DM_VERSION_PATCHLEVEL;
    dmi.data_size = sizeof(dmi);
    dmi.data_start = sizeof(dmi);

    if (check_only) {
        long r = sys3(SYS_ioctl, fd, (long)DM_VERSION_CMD, (long)&dmi);
        sys1(SYS_close, fd);
        if (r < 0) {
            write_str(2, "dmremove: DM_VERSION failed errno=");
            write_uint(2, (uint32_t)(-r));
            write_str(2, "\n");
            return (int)(-r);
        }
        write_str(1, "dm v");
        write_uint(1, dmi.version[0]);
        write_str(1, ".");
        write_uint(1, dmi.version[1]);
        write_str(1, ".");
        write_uint(1, dmi.version[2]);
        write_str(1, "\n");
        return 0;
    }

    const char *name = argv[1];
    unsigned i = 0;
    for (; name[i] && i + 1 < sizeof(dmi.name); i++) {
        dmi.name[i] = name[i];
    }
    if (name[i] != '\0') {
        sys1(SYS_close, fd);
        write_str(2, "dmremove: name too long\n");
        return 36;
    }

    long r = sys3(SYS_ioctl, fd, (long)DM_DEV_REMOVE_CMD, (long)&dmi);
    sys1(SYS_close, fd);
    if (r < 0) {
        write_str(2, "dmremove: DM_DEV_REMOVE(");
        write_str(2, name);
        write_str(2, ") failed errno=");
        write_uint(2, (uint32_t)(-r));
        write_str(2, "\n");
        return (int)(-r);
    }
    return 0;
}

#ifndef __ANDROID_BUILD__
__attribute__((naked)) void _start(void) {
    __asm__ volatile(
        "ldr x0, [sp]\n"
        "add x1, sp, #8\n"
        "bl dm_main\n"
        "mov x8, #93\n"
        "svc #0\n"
    );
}
#else
int main(int argc, char **argv) {
    return dm_main((long)argc, argv);
}
#endif
