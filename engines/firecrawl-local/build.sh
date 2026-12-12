#!/bin/bash
# Build the firecrawl-local engine image and print the numbers the README records:
# build time, image size, binary size and binary sha256.
#
#   bash engines/firecrawl-local/build.sh
#   FW_ENGINE=docker bash engines/firecrawl-local/build.sh
#   FW_IMAGE=localhost/fw-firecrawl-local:test bash engines/firecrawl-local/build.sh
#
# The store layout lands in $FW_BINARY_OUT (default: a temp folder): the binary, its
# .sha256, firecrawl-local-entrypoint (the only supported launcher) and
# firecrawl-local-healthcheck.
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

# Copy the store layout out of the image; works with podman and any docker builder.
cid=$("$engine" create "$tag")
for name in firecrawl-local firecrawl-local-entrypoint firecrawl-local-healthcheck; do
  "$engine" cp "$cid:/usr/local/bin/$name" "$out/$name" >/dev/null
done
"$engine" rm "$cid" >/dev/null
(cd "$out" && sha256sum firecrawl-local > firecrawl-local.sha256)
(cd "$here" && sha256sum Containerfile entrypoint.sh healthcheck.sh build.sh) \
  | sha256sum | cut -d' ' -f1 > "$out/recipe.sha256"

size=$("$engine" image inspect --format '{{.Size}}' "$tag")
echo "image:          $tag"
echo "build seconds:  $((end - start))"
echo "image bytes:    $size ($((size / 1000000)) MB)"
echo "binary bytes:   $(stat -c %s "$out/firecrawl-local")"
echo "binary sha256:  $(cut -d' ' -f1 "$out/firecrawl-local.sha256")"
echo "store layout:   $out"
