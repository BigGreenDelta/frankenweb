#!/usr/bin/env bash
# Copy the tested image from an OCI archive to a registry, byte for byte, as VERSION and
# as latest. Prints the digest. Running it again is harmless. The image workflow uses it
# twice: against a throwaway local registry on every run, and against ghcr.io to publish.
#
#   scripts/publish-image.sh ARCHIVE REPOSITORY VERSION
set -euo pipefail

if [[ $# != 3 || ! $3 =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "usage: scripts/publish-image.sh ARCHIVE REPOSITORY VERSION" >&2
  exit 2
fi
archive="oci-archive:$1"
tls=true
[[ $2 != 127.0.0.1:* ]] || tls=false

digest="$(skopeo inspect --format '{{.Digest}}' "$archive")"
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
for tag in "$3" latest; do
  skopeo copy --quiet --preserve-digests --dest-tls-verify="$tls" "$archive" "docker://$2:$tag" >&2
  arrived="$(skopeo inspect --no-tags --tls-verify="$tls" --format '{{.Digest}}' "docker://$2:$tag")"
  if [[ $arrived != "$digest" ]]; then
    echo "$2:$tag is $arrived, expected $digest" >&2
    exit 1
  fi
done
echo "$digest"
