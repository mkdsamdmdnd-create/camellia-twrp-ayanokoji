#!/usr/bin/env bash
# queued-build.sh - push, start the cloud TWRP build, wait, and put the finished
# boot image in out/.  It sends a desktop notification on success and failure.
#
# Usage:  bash work/queued-build.sh
#         bash work/queued-build.sh --no-push   (build the current remote commit)
#
# Needs: git, "GitHub CLI" (gh).  If gh is not in PATH, set GH=/path/to/gh.exe.

set -u

cd "$(git rev-parse --show-toplevel)" || exit 1

GH="${GH:-gh}"
if ! command -v "$GH" >/dev/null 2>&1; then
    GH="C:/Program Files/GitHub CLI/gh.exe"
fi

IMG_NAME="TWRP-3.8.0-Ayanokoji-camellia-boot.img"
ARTIFACT="twrp-camellia-source-boot-img"
WF="build.yml"

notify() {  # notify <Info|Error> <text>
    local lvl="$1"; shift
    echo "[notify:$lvl] $*"
    if [ -f work/notify.ps1 ]; then
        powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(cygpath -w work/notify.ps1 2>/dev/null || echo work/notify.ps1)" \
            -Title "TWRP build" -Message "$*" -Level "$lvl" >/dev/null 2>&1 || true
    fi
}

PUSH=1
[ "${1:-}" = "--no-push" ] && PUSH=0

if [ "$PUSH" = "1" ]; then
    ahead=$(git rev-list --count @{u}..HEAD 2>/dev/null || echo 0)
    if [ "${ahead:-0}" -gt 0 ]; then
        echo "Pushing $ahead commit(s) to origin..."
        git push origin HEAD || { notify Error "git push failed"; exit 1; }
    else
        echo "Nothing to push (remote is up to date)."
    fi
fi

echo "Starting workflow $WF ..."
"$GH" workflow run "$WF" --ref main || {
    # A push already starts the run; a dispatch can race with it.
    echo "Dispatch failed or not needed, looking for the latest run..."
}

run_id=""
for _ in $(seq 1 30); do
    sleep 10
    run_id=$("$GH" run list --workflow="$WF" --limit=1 --json databaseId,status --jq '.[0].databaseId' 2>/dev/null)
    [ -n "$run_id" ] && [ "$run_id" != "null" ] && break
done
if [ -z "$run_id" ] || [ "$run_id" = "null" ]; then
    notify Error "No workflow run found. Check GitHub Actions."
    exit 1
fi
echo "Watching run $run_id (this takes about 50 minutes)..."
echo "https://github.com/$(git remote get-url origin | sed -E 's#.*github\.com[:/]([^/]+/[^/.]+).*#\1#')/actions/runs/$run_id"

if "$GH" run watch "$run_id" --exit-status --interval 60; then
    echo "Build succeeded. Downloading the boot image..."
    mkdir -p out
    rm -f "out/$IMG_NAME" "out/$IMG_NAME.md5"
    if "$GH" run download "$run_id" -n "$ARTIFACT" -D out/; then
        if [ -f "out/$IMG_NAME" ]; then
            ( cd out && md5sum "$IMG_NAME" | tee "$IMG_NAME.md5" )
            notify Info "Build OK. Image is in out/$IMG_NAME"
            exit 0
        fi
    fi
    notify Error "Build passed but the artifact download failed. Open run $run_id."
    exit 1
fi

echo "Build failed. Last lines:"
"$GH" run view "$run_id" --log-failed 2>/dev/null | tail -40
notify Error "Build FAILED. Run $run_id - see BUGS.md"
exit 1
