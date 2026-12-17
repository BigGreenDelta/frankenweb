#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ $# != 1 || ! ${FW_REGISTRY_REPO:-} =~ ^[a-zA-Z0-9.:-]+(/[a-z0-9._-]+)+$ ]]; then
    echo "Usage: FW_REGISTRY_REPO=host/repository/frankenweb $0 REVISION" >&2
    exit 2
fi
cd "$(dirname "${BASH_SOURCE[0]}")/.."
revision=$(git --no-replace-objects rev-parse --verify --end-of-options "$1^{commit}")
tag="$FW_REGISTRY_REPO:$revision"
registry=${FW_REGISTRY_REPO%%/*}
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/context" "$work/auth" "$work/build-auth"

if [[ ${FW_REGISTRY_TOKEN_REF:-} == op://* && -n ${FW_REGISTRY_USER:-} ]]; then
    jq -n --arg host "$registry" '{credHelpers:{($host):"fw-release"}}' >"$work/auth/config.json"
    printf '%s\n' \
        '#!/usr/bin/env bash' \
        'set -euo pipefail' \
        '[[ $1 == get ]]' \
        'op read --no-newline "$FW_REGISTRY_TOKEN_REF" 2>/dev/null |' \
        '    jq -eRs --arg user "$FW_REGISTRY_USER" '\''select(length > 0) | {Username:$user,Secret:.}'\''' \
        >"$work/docker-credential-fw-release"
    chmod 700 "$work/docker-credential-fw-release"
elif [[ $registry != 127.0.0.1:* || -n ${FW_REGISTRY_TOKEN_REF:-}${FW_REGISTRY_USER:-} ]]; then
    echo "Set FW_REGISTRY_USER and FW_REGISTRY_TOKEN_REF (an op:// reference)." >&2
    exit 2
fi

git --no-replace-objects -c tar.umask=0022 archive "$revision" |
    tar -xpf - -C "$work/context"
time DOCKER_CONFIG="$work/build-auth" buildctl build --frontend dockerfile.v0 \
    --local "context=$work/context" --local "dockerfile=$work/context/deploy" \
    --opt filename=Containerfile --opt platform=linux/amd64 \
    --opt "label:org.opencontainers.image.revision=$revision" \
    --output "type=docker,name=$tag,dest=$work/image.tar" >&2

# Isolate Crane from any saved Docker login. The helper returns credentials on stdout.
time PATH="$work:$PATH" DOCKER_CONFIG="$work/auth" \
    crane push "$work/image.tar" "$tag" --image-refs "$work/refs" >&2
ref=$(cat "$work/refs")
digest=${ref#"$FW_REGISTRY_REPO@"}
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]]
printf '%s\n' "$digest"
