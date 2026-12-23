#!/usr/bin/env bash
# Dependencies are supplied by the caller. No downloads or ambient credentials.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../../.." && pwd)
deps=$(realpath "${1:?pass directory containing brain, neptune, bun and venv}")
test "$(git -C "$deps/brain" rev-parse HEAD)" = 35247fd397366231bad5c2b986c9c1134a78a495
test "$(git -C "$deps/neptune" rev-parse HEAD)" = bcf9ead3b178254723acdb7177e359a0bc7009ba
for rival in brain neptune; do
    git -C "$deps/$rival" diff --exit-code HEAD --quiet
done
python_root=$(dirname "$(dirname "$(realpath "$deps/venv/bin/python")")")
python_mount=()
if [[ $python_root != /usr ]]; then python_mount=(--ro-bind "$python_root" "$python_root"); fi
exec bwrap --die-with-parent --unshare-all --ro-bind /usr /usr \
    --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --dev /dev --proc /proc --tmpfs /tmp --tmpfs /work \
    "${python_mount[@]}" --ro-bind "$deps/venv" /venv \
    --ro-bind "$deps/brain" /brain --ro-bind "$deps/neptune" /neptune \
    --ro-bind "$deps/bun" /tools/bun --ro-bind "$repo/coldmemory" /repo/coldmemory \
    --ro-bind "$here/arena.py" /arena.py --chdir /work --clearenv \
    --setenv HOME /work --setenv PATH /tools:/usr/bin --setenv LANG C.UTF-8 \
    --setenv PYTHONPATH /repo:/neptune /venv/bin/python -B /arena.py
