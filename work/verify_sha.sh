#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
IMG="${1:-$ROOT/TWRP-lpfix.img}"
[ "${IMG#/}" = "$IMG" ] && IMG="$PWD/$IMG"
cd /tmp
rm -rf twrpchk4 && mkdir twrpchk4 && cd twrpchk4
python3 - "$IMG" <<'PY'
import gzip, struct, sys
d = open(sys.argv[1], "rb").read()
f = struct.unpack_from("<10I", d, 8); ps = f[7]; ks = f[0]
cpio = gzip.decompress(d[ps + ((ks + ps - 1) // ps) * ps:][:f[2]])
open("ramdisk.cpio", "wb").write(cpio)
PY
cpio -idm < ramdisk.cpio >/dev/null 2>&1
sha256sum -c ramdisk-files.sha256sum >/tmp/sha.out 2>&1
cat /tmp/sha.out
echo "--- files ---"
for f in system/bin/lpfix.sh system/bin/injecttwrp system/bin/lpmeta system/bin/vbmeta-flash.sh system/bin/nvt-touch-resume.sh system/bin/format-data.sh system/bin/dmremove system/bin/dmctl system/bin/twrp-tools.sh system/bin/partdoc system/bin/partial-flash system/bin/payload_tool; do
    [ -e "$f" ] && ls -l "$f"
done
bash -n /tmp/twrpchk4/system/bin/injecttwrp && echo "injecttwrp syntax OK"
