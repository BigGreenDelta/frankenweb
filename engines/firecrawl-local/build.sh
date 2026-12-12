#!/bin/bash
# Build the firecrawl-local engine image and print the numbers the README records:
# build time, image size, binary size and binary sha256.
#
#   bash engines/firecrawl-local/build.sh
#   FW_ENGINE=docker bash engines/firecrawl-local/build.sh
#   FW_IMAGE=localhost/fw-firecrawl-local:test bash engines/firecrawl-local/build.sh
#
# The binary and its .sha256 also land in $FW_BINARY_OUT (default: a temp folder).
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
engine=${FW_ENGINE:-podman}
tag=${FW_IMAGE:-localhost/frankenweb-firecrawl-local:0.1.1}
out=${FW_BINARY_OUT:-$(mktemp -d)}
mkdir -p "$out"

opts=()
if [ "$engine" = podman ]; then
  # docker format keeps HEALTHCHECK; OCI format drops it.
  opts+=(--format docker --jobs "$(nproc)")
fi

start=$(date +%s)
"$engine" build "${opts[@]}" -t "$tag" -f "$here/Containerfile" "$here"
end=$(date +%s)

# Copy the binary out of the image; works with podman and with any docker builder.
cid=$("$engine" create "$tag")
"$engine" cp "$cid:/usr/local/bin/firecrawl-local" "$out/firecrawl-local" >/dev/null
"$engine" rm "$cid" >/dev/null
(cd "$out" && sha256sum firecrawl-local > firecrawl-local.sha256)

size=$("$engine" image inspect --format '{{.Size}}' "$tag")
echo "image:          $tag"
echo "build seconds:  $((end - start))"
echo "image bytes:    $size ($((size / 1000000)) MB)"
echo "binary bytes:   $(stat -c %s "$out/firecrawl-local")"
echo "binary sha256:  $(cut -d' ' -f1 "$out/firecrawl-local.sha256")"
echo "binary at:      $out/firecrawl-local"
