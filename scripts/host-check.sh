#!/usr/bin/env bash
# Checks CI cannot run: the built image (marker `container`) and a running deploy
# (marker `host`), and the store against real uv (marker `uv`). Run from the repository
# root on a machine with podman or docker.
#
#   scripts/host-check.sh [--build] [--host URL]
#
#   --build      build the image from this checkout first (tag localhost/frankenweb:dev,
#                or FW_TEST_IMAGE when set)
#   --host URL   also check a running deploy at URL, e.g. http://<host>:9555
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/.."

build=0
host=""
while [ $# -gt 0 ]; do
  case "$1" in
    --build) build=1; shift ;;
    --host) host="${2:?--host needs a URL}"; shift 2 ;;
    *) echo "usage: scripts/host-check.sh [--build] [--host URL]" >&2; exit 2 ;;
  esac
done

rt="${FW_CONTAINER_RT:-$(command -v podman || command -v docker || true)}"
[ -n "$rt" ] || { echo "no container runtime (podman or docker)" >&2; exit 1; }
image="${FW_TEST_IMAGE:-localhost/frankenweb:dev}"
if [ "$build" = 1 ]; then
  "$rt" build -t "$image" -f deploy/Containerfile .
fi

# The store against real uv (network, about 200 MB under FW_UV_TEST_DIR), with the uv
# the image pins: store behaviour depends on its version, and a host's own uv may be
# older (too old to know the pinned interpreter).
pin="$(sed -n 's|.*ghcr.io/astral-sh/uv:\([0-9.]*\)@.*|\1|p' deploy/Containerfile | head -1)"
uvbin="$(uvx --from "uv==$pin" python -c 'import uv; print(uv.find_uv_bin())')"
uvdir="$(mktemp -d -p "${FW_UV_TEST_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}}" fw-uv-check.XXXXXX)"
PATH="$(dirname "$uvbin"):$PATH" FW_UV_TEST_DIR="$uvdir" \
  uv run pytest -m uv -n auto tests/test_store_uv.py || { rm -rf "$uvdir"; exit 1; }
rm -rf "$uvdir"
# One stack per test module: loadfile keeps a module's tests on one worker.
FW_CONTAINER_RT="$rt" FW_TEST_IMAGE="$image" \
  uv run pytest -m container -n auto --dist loadfile tests/test_container.py tests/test_container_admin.py
if [ -n "$host" ]; then
  FW_HOST_URL="$host" uv run pytest -m host -n auto tests/test_host.py
fi
