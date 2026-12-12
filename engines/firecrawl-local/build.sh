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

opts=()
if [ "$engine" = podman ]; then
  # docker format keeps HEALTHCHECK; OCI format drops it.
  opts+=(--format docker --jobs "$(nproc)")
fi

start=$(date +%s)
"$engine" build "${opts[@]}" -t "$tag" -f "$here/Containerfile" "$here"
end=$(date +%s)

# Same builder stage, from the cache: only the binary and its hash.
"$engine" build "${opts[@]}" --target binary --output "type=local,dest=$out" \
  -f "$here/Containerfile" "$here" >/dev/null

size=$("$engine" image inspect --format '{{.Size}}' "$tag")
echo "image:          $tag"
echo "build seconds:  $((end - start))"
echo "image bytes:    $size ($((size / 1000000)) MB)"
echo "binary bytes:   $(stat -c %s "$out/firecrawl-local")"
echo "binary sha256:  $(cut -d' ' -f1 "$out/firecrawl-local.sha256")"
echo "binary at:      $out/firecrawl-local"
