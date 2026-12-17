/* Minimal static AArch64 device-mapper controller via /dev/device-mapper.
 * Supports:
 *   dmctl --version
 *   dmctl list
 *   dmctl table <name>
 *   dmctl remove <name>
 *   dmctl map <name> <rw|ro> <phys_dev:phys_start:len_sectors> ...
 *   dmctl count
 *   dmctl exists <name>
 *   dmctl status <name>
 */
#include <stdint.h>
#ifdef __ANDROID_BUILD__
#include <errno.h>
#include <unistd.h>
#endif

#define AT_FDCWD (-100)
#define O_RDWR 2

#define PROT_READ 1
#define PROT_WRITE 2
#define MAP_PRIVATE 0x02
#define MAP_ANONYMOUS 0x20

#define S_IFBLK 0060000

#define DM_VERSION_MAJOR 4
#define DM_VERSION_MINOR 0
#define DM_VERSION_PATCHLEVEL 0

#define DM_VERSION_CMD     0xc138fd00U
#define DM_LIST_DEVICES    0xc138fd02U
#define DM_DEV_CREATE      0xc138fd03U
#define DM_DEV_REMOVE      0xc138fd04U
#define DM_DEV_SUSPEND     0xc138fd06U
#define DM_DEV_STATUS      0xc138fd07U
#define DM_TABLE_LOAD      0xc138fd09U
#define DM_TABLE_STATUS    0xc138fd0cU

#define DM_READONLY_FLAG        (1U << 0)
#define DM_STATUS_TABLE_FLAG    (1U << 4)
#define DM_ACTIVE_PRESENT_FLAG  (1U << 5)

#ifndef ENXIO
#define ENXIO 6
#endif

#define SYS_ioctl      29
#define SYS_mknodat    33
#define SYS_mkdirat    34
#define SYS_unlinkat   35
#define SYS_symlinkat  36
#define SYS_openat     56
#define SYS_close      57
#define SYS_write      64
#define SYS_newfstatat 79
#define SYS_nanosleep  101
#define SYS_munmap     215
#define SYS_mmap       222

#define IOCTL_BUF_SZ 32768U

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

struct dm_target_spec {
    uint64_t sector_start;
    uint64_t length;
    int32_t status;
    uint32_t next;
    char target_type[16];
};

struct dm_name_list {
    uint64_t dev;
    uint32_t next;
    char name[0];
};

struct timespec_min {
    long tv_sec;
    long tv_nsec;
};

#ifndef __ANDROID_BUILD__
static inline long sys1(long nr, long a0) {
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x8) : "memory");
    return x0;
}

static inline long sys2(long nr, long a0, long a1) {
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x1), "r"(x8) : "memory");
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

static inline long sys6(long nr, long a0, long a1, long a2, long a3, long a4, long a5) {
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    register long x3 __asm__("x3") = a3;
    register long x4 __asm__("x4") = a4;
    register long x5 __asm__("x5") = a5;
    __asm__ volatile("svc #0" : "+r"(x0) : "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5), "r"(x8) : "memory");
    return x0;
}
#else
static inline long sys1(long nr, long a0) {
    long r = syscall(nr, a0);
    return r < 0 ? -errno : r;
}

static inline long sys2(long nr, long a0, long a1) {
    long r = syscall(nr, a0, a1);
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

static inline long sys6(long nr, long a0, long a1, long a2, long a3, long a4, long a5) {
    long r = syscall(nr, a0, a1, a2, a3, a4, a5);
    return r < 0 ? -errno : r;
}
#endif

static unsigned str_len(const char *s) {
    unsigned n = 0;
    while (s[n]) n++;
    return n;
}

static void write_all_fd(int fd, const char *s, unsigned n) {
    unsigned off = 0;
    while (off < n) {
        long w = sys3(SYS_write, fd, (long)(s + off), (long)(n - off));
        if (w == -4) continue;
        if (w <= 0) break;
        off += (unsigned)w;
    }
}

static void write_str(int fd, const char *s) {
    unsigned n = str_len(s);
    if (n > 0) write_all_fd(fd, s, n);
}

static void write_u64(int fd, uint64_t v) {
    char buf[24];
    char tmp[24];
    int i = 0, j = 0;
    if (v == 0) {
        buf[i++] = '0';
    } else {
        while (v > 0) {
            tmp[j++] = (char)('0' + (v % 10));
            v /= 10;
        }
        while (j > 0) buf[i++] = tmp[--j];
    }
    write_all_fd(fd, buf, (unsigned)i);
}

static int str_eq(const char *a, const char *b) {
    while (*a && *b) {
        if (*a != *b) return 0;
        a++;
        b++;
    }
    return *a == *b;
}

static void zero_mem(void *p, unsigned n) {
    uint8_t *b = (uint8_t *)p;
    for (unsigned i = 0; i < n; i++) b[i] = 0;
}

static int parse_u64(const char *s, uint64_t *out) {
    if (!*s) return -1;
    uint64_t v = 0;
    for (; *s; s++) {
        if (*s < '0' || *s > '9') return -1;
        v = v * 10 + (uint64_t)(*s - '0');
    }
    *out = v;
    return 0;
}

static uint32_t dm_minor(uint64_t dev) {
    return (uint32_t)((dev & 0xffU) | ((dev >> 12) & ~0xffULL));
}

static void init_dmi(struct dm_ioctl *dmi, uint32_t sz, const char *name) {
    zero_mem(dmi, sizeof(*dmi));
    dmi->version[0] = DM_VERSION_MAJOR;
    dmi->version[1] = DM_VERSION_MINOR;
    dmi->version[2] = DM_VERSION_PATCHLEVEL;
    dmi->data_size = sz;
    dmi->data_start = sizeof(*dmi);
    if (name) {
        for (unsigned i = 0; name[i] && i + 1 < sizeof(dmi->name); i++) {
            dmi->name[i] = name[i];
        }
    }
}

static void format_dm_path(char *out, uint32_t minor) {
    const char *pfx = "/dev/block/dm-";
    unsigned i = 0;
    while (pfx[i]) { out[i] = pfx[i]; i++; }
    char tmp[16];
    int j = 0;
    if (minor == 0) {
        tmp[j++] = '0';
    } else {
        while (minor > 0) {
            tmp[j++] = (char)('0' + (minor % 10));
            minor /= 10;
        }
    }
    while (j > 0) out[i++] = tmp[--j];
    out[i] = '\0';
}

static void format_mapper_path(char *out, unsigned cap, const char *name) {
    const char *pfx = "/dev/block/mapper/";
    unsigned i = 0;
    while (pfx[i] && i + 1 < cap) { out[i] = pfx[i]; i++; }
    for (unsigned j = 0; name[j] && i + 1 < cap; j++) out[i++] = name[j];
    out[i] = '\0';
}

static int cmd_list(long fd, uint8_t *buf) {
    struct dm_ioctl *dmi = (struct dm_ioctl *)buf;
    init_dmi(dmi, IOCTL_BUF_SZ, 0);
    long r = sys3(SYS_ioctl, fd, (long)DM_LIST_DEVICES, (long)dmi);
    if (r < 0) return (int)(-r);
    struct dm_name_list *nl = (struct dm_name_list *)(buf + dmi->data_start);
    if (!nl->dev && nl->name[0] == '\0') return 0;
    while (1) {
        struct dm_ioctl st;
        init_dmi(&st, sizeof(st), nl->name);
        long sr = sys3(SYS_ioctl, fd, (long)DM_DEV_STATUS, (long)&st);
        uint32_t minor = dm_minor(nl->dev);
        write_str(1, "dm-");
        write_u64(1, minor);
        write_str(1, "\t");
        write_str(1, nl->name);
        if (sr >= 0) {
            write_str(1, "\topen=");
            write_u64(1, (uint64_t)(st.open_count < 0 ? 0 : st.open_count));
            write_str(1, (st.flags & DM_READONLY_FLAG) ? "\tro" : "\trw");
            write_str(1, (st.flags & DM_ACTIVE_PRESENT_FLAG) ? "\tactive" : "\tinactive");
        }
        write_str(1, "\n");
        if (nl->next == 0) break;
        nl = (struct dm_name_list *)((uint8_t *)nl + nl->next);
    }
    return 0;
}

static int cmd_table(long fd, uint8_t *buf, const char *name) {
    struct dm_ioctl *dmi = (struct dm_ioctl *)buf;
    init_dmi(dmi, IOCTL_BUF_SZ, name);
    dmi->flags = DM_STATUS_TABLE_FLAG;
    long r = sys3(SYS_ioctl, fd, (long)DM_TABLE_STATUS, (long)dmi);
    if (r < 0) return (int)(-r);
    uint8_t *cur = buf + dmi->data_start;
    for (uint32_t t = 0; t < dmi->target_count; t++) {
        struct dm_target_spec *sp = (struct dm_target_spec *)cur;
        const char *params = (const char *)(sp + 1);
        write_u64(1, sp->sector_start);
        write_str(1, " ");
        write_u64(1, sp->length);
        write_str(1, " ");
        write_str(1, sp->target_type);
        write_str(1, " ");
        write_str(1, params);
        write_str(1, "\n");
        if (sp->next == 0) break;
        cur = buf + dmi->data_start + sp->next;
    }
    return 0;
}

static int cmd_remove(long fd, const char *name) {
    struct dm_ioctl dmi;
    init_dmi(&dmi, sizeof(dmi), name);
    long r = sys3(SYS_ioctl, fd, (long)DM_DEV_REMOVE, (long)&dmi);
    if (r < 0) return (int)(-r);
    char mpath[160];
    format_mapper_path(mpath, sizeof(mpath), name);
    sys3(SYS_unlinkat, AT_FDCWD, (long)mpath, 0);
    return 0;
}

static int cmd_count(long fd, uint8_t *buf) {
    struct dm_ioctl *dmi = (struct dm_ioctl *)buf;
    init_dmi(dmi, IOCTL_BUF_SZ, 0);
    long r = sys3(SYS_ioctl, fd, (long)DM_LIST_DEVICES, (long)dmi);
    if (r < 0) return (int)(-r);
    struct dm_name_list *nl = (struct dm_name_list *)(buf + dmi->data_start);
    uint64_t n = 0;
    if (!nl->dev && nl->name[0] == '\0') { write_u64(1, 0); write_str(1, "\n"); return 0; }
    while (1) { n++; if (nl->next == 0) break; nl = (struct dm_name_list *)((uint8_t *)nl + nl->next); }
    write_u64(1, n); write_str(1, "\n");
    return 0;
}

static int cmd_exists(long fd, const char *name) {
    struct dm_ioctl st;
    init_dmi(&st, sizeof(st), name);
    long r = sys3(SYS_ioctl, fd, (long)DM_DEV_STATUS, (long)&st);
    if (r == -ENXIO) return 1;
    if (r < 0) return (int)(-r);
    write_str(1, "yes\n");
    return 0;
}

static int cmd_status(long fd, const char *name) {
    struct dm_ioctl st;
    init_dmi(&st, sizeof(st), name);
    long r = sys3(SYS_ioctl, fd, (long)DM_DEV_STATUS, (long)&st);
    if (r < 0) return (int)(-r);
    write_str(1, "name="); write_str(1, st.name[0] ? st.name : name);
    write_str(1, " open="); write_u64(1, (uint64_t)(st.open_count < 0 ? 0 : st.open_count));
    write_str(1, " targets="); write_u64(1, st.target_count);
    write_str(1, (st.flags & DM_READONLY_FLAG) ? " ro" : " rw");
    write_str(1, (st.flags & DM_ACTIVE_PRESENT_FLAG) ? " active" : " inactive");
    write_str(1, "\n");
    return 0;
}

static int cmd_map(long fd, uint8_t *buf, long argc, char **argv) {
    /* argv: map <name> <rw|ro> <dev:phys_start:len>... */
    if (argc < 5) {
        write_str(2, "usage: dmctl map <name> <rw|ro> <dev:phys_start:len>...\n");
        return 2;
    }
    const char *name = argv[2];
    int readonly = str_eq(argv[3], "ro");
    if (!readonly && !str_eq(argv[3], "rw")) {
        write_str(2, "dmctl: mode must be rw or ro\n");
        return 2;
    }
    if (str_len(name) + 1 >= 128) return 36;

    struct dm_ioctl st;
    init_dmi(&st, sizeof(st), name);
    int created = 0;
    long sr = sys3(SYS_ioctl, fd, (long)DM_DEV_STATUS, (long)&st);
    if (sr == -ENXIO) {
        init_dmi(&st, sizeof(st), name);
        if (readonly) st.flags |= DM_READONLY_FLAG;
        long cr = sys3(SYS_ioctl, fd, (long)DM_DEV_CREATE, (long)&st);
        if (cr < 0) {
            write_str(2, "dmctl: DM_DEV_CREATE failed errno=");
            write_u64(2, (uint64_t)(-cr));
            write_str(2, "\n");
            return (int)(-cr);
        }
        created = 1;
    } else if (sr < 0) {
        return (int)(-sr);
    }

    struct dm_ioctl *dmi = (struct dm_ioctl *)buf;
    init_dmi(dmi, IOCTL_BUF_SZ, name);
    if (readonly) dmi->flags |= DM_READONLY_FLAG;

    uint32_t offset = sizeof(struct dm_ioctl);
    uint64_t logical_start = 0;
    uint32_t tcount = 0;

    for (long ai = 4; ai < argc; ai++) {
        const char *arg = argv[ai];
        /* Split <dev>:<phys_start>:<len> from the right so ':' in paths works if any */
        int nlen = (int)str_len(arg);
        int c2 = -1, c1 = -1;
        for (int k = nlen - 1; k >= 0; k--) {
            if (arg[k] == ':') {
                if (c2 < 0) c2 = k;
                else { c1 = k; break; }
            }
        }
        if (c1 <= 0 || c2 <= c1 + 1 || c2 >= nlen - 1) {
            write_str(2, "dmctl: invalid extent spec\n");
            if (created) cmd_remove(fd, name);
            return 22;
        }
        char phys_buf[32], len_buf[32];
        int p_len = c2 - c1 - 1;
        int l_len = nlen - c2 - 1;
        if (p_len <= 0 || p_len >= 32 || l_len <= 0 || l_len >= 32) return 22;
        for (int k = 0; k < p_len; k++) phys_buf[k] = arg[c1 + 1 + k];
        phys_buf[p_len] = '\0';
        for (int k = 0; k < l_len; k++) len_buf[k] = arg[c2 + 1 + k];
        len_buf[l_len] = '\0';

        uint64_t phys_start = 0, seg_len = 0;
        if (parse_u64(phys_buf, &phys_start) < 0 || parse_u64(len_buf, &seg_len) < 0 || seg_len == 0) {
            write_str(2, "dmctl: invalid extent numbers\n");
            if (created) cmd_remove(fd, name);
            return 22;
        }

        unsigned plen = (unsigned)c1 + 1U + (unsigned)p_len + 1U;
        unsigned raw_sz = (unsigned)sizeof(struct dm_target_spec) + plen;
        unsigned stride = (raw_sz + 7U) & ~7U;
        if (offset + stride > IOCTL_BUF_SZ) {
            if (created) cmd_remove(fd, name);
            return 12;
        }

        struct dm_target_spec *sp = (struct dm_target_spec *)(buf + offset);
        zero_mem(sp, stride);
        sp->sector_start = logical_start;
        sp->length = seg_len;
        sp->status = 0;
        sp->next = stride;
        const char *tt = "linear";
        for (unsigned k = 0; tt[k]; k++) sp->target_type[k] = tt[k];

        char *param = (char *)(sp + 1);
        unsigned pi = 0;
        for (int k = 0; k < c1; k++) param[pi++] = arg[k];
        param[pi++] = ' ';
        for (int k = 0; k < p_len; k++) param[pi++] = phys_buf[k];
        param[pi] = '\0';

        logical_start += seg_len;
        offset += stride;
        tcount++;
    }

    dmi->target_count = tcount;
    dmi->data_size = offset;
    long lr = sys3(SYS_ioctl, fd, (long)DM_TABLE_LOAD, (long)dmi);
    if (lr < 0) {
        write_str(2, "dmctl: DM_TABLE_LOAD failed errno=");
        write_u64(2, (uint64_t)(-lr));
        write_str(2, "\n");
        if (created) cmd_remove(fd, name);
        return (int)(-lr);
    }

    init_dmi(&st, sizeof(st), name);
    if (readonly) st.flags |= DM_READONLY_FLAG;
    long rr = sys3(SYS_ioctl, fd, (long)DM_DEV_SUSPEND, (long)&st);
    if (rr < 0) {
        write_str(2, "dmctl: DM_DEV_SUSPEND(resume) failed errno=");
        write_u64(2, (uint64_t)(-rr));
        write_str(2, "\n");
        if (created) cmd_remove(fd, name);
        return (int)(-rr);
    }

    uint32_t minor = dm_minor(st.dev);
    char dm_path[32];
    format_dm_path(dm_path, minor);

    uint8_t stbuf[256];
    int have_node = 0;
    struct timespec_min ts;
    ts.tv_sec = 0;
    ts.tv_nsec = 20000000L;
    for (int w = 0; w < 25; w++) {
        if (sys4(SYS_newfstatat, AT_FDCWD, (long)dm_path, (long)stbuf, 0) == 0) {
            have_node = 1;
            break;
        }
        sys2(SYS_nanosleep, (long)&ts, 0);
    }
    if (!have_node) {
        sys4(SYS_mknodat, AT_FDCWD, (long)dm_path, S_IFBLK | 0600, (long)st.dev);
    }

    sys3(SYS_mkdirat, AT_FDCWD, (long)"/dev/block/mapper", 0755);
    char mpath[160];
    format_mapper_path(mpath, sizeof(mpath), name);
    sys3(SYS_unlinkat, AT_FDCWD, (long)mpath, 0);
    sys3(SYS_symlinkat, (long)dm_path, AT_FDCWD, (long)mpath);

    write_str(1, dm_path);
    write_str(1, "\n");
    return 0;
}

int dm_main(long argc, char **argv) {
    if (argc < 2) {
        write_str(2, "usage: dmctl <list|table|map|remove|count|exists|status|--version> ...\n");
        return 2;
    }

    long fd = sys4(SYS_openat, AT_FDCWD, (long)"/dev/device-mapper", O_RDWR, 0);
    if (fd < 0) {
        write_str(2, "dmctl: open /dev/device-mapper failed errno=");
        write_u64(2, (uint64_t)(-fd));
        write_str(2, "\n");
        return (int)(-fd);
    }

    if (str_eq(argv[1], "--version")) {
        struct dm_ioctl dmi;
        init_dmi(&dmi, sizeof(dmi), 0);
        long r = sys3(SYS_ioctl, fd, (long)DM_VERSION_CMD, (long)&dmi);
        sys1(SYS_close, fd);
        if (r < 0) return (int)(-r);
        write_str(1, "dm v");
        write_u64(1, dmi.version[0]);
        write_str(1, ".");
        write_u64(1, dmi.version[1]);
        write_str(1, ".");
        write_u64(1, dmi.version[2]);
        write_str(1, "\n");
        return 0;
    }

    if (str_eq(argv[1], "remove") && argc == 3) {
        int rc = cmd_remove(fd, argv[2]);
        sys1(SYS_close, fd);
        return rc;
    }
    if (str_eq(argv[1], "exists") && argc == 3) {
        int rc = cmd_exists(fd, argv[2]);
        sys1(SYS_close, fd);
        return rc;
    }
    if (str_eq(argv[1], "status") && argc == 3) {
        int rc = cmd_status(fd, argv[2]);
        sys1(SYS_close, fd);
        return rc;
    }

    long mbuf = sys6(SYS_mmap, 0, IOCTL_BUF_SZ, PROT_READ | PROT_WRITE,
                     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (mbuf < 0 && mbuf > -4096) {
        sys1(SYS_close, fd);
        return 12;
    }
    uint8_t *buf = (uint8_t *)mbuf;
    int rc = 2;
    if (str_eq(argv[1], "list")) {
        rc = cmd_list(fd, buf);
    } else if (str_eq(argv[1], "count")) {
        rc = cmd_count(fd, buf);
    } else if (str_eq(argv[1], "table") && argc == 3) {
        rc = cmd_table(fd, buf, argv[2]);
    } else if (str_eq(argv[1], "map")) {
        rc = cmd_map(fd, buf, argc, argv);
    } else {
        write_str(2, "usage: dmctl <list|table|map|remove|count|exists|status|--version> ...\n");
    }

    sys2(SYS_munmap, (long)buf, IOCTL_BUF_SZ);
    sys1(SYS_close, fd);
    return rc;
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
