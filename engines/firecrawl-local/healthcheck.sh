#!/bin/bash
# Health check for the firecrawl-local engine. Exit 0 only when both hold:
#   1. GET /health answers 200 from Firecrawl Local;
#   2. OPTIONS /v2/search answers 501 with code CLOUD_ONLY.
# Firecrawl Local gives the second answer only with FIRECRAWL_CLOUD=off. With the
# cloud hand-off on (auto or search) it answers 403 here, so the check fails.
#
# Plain bash with /dev/tcp: the runtime image has no curl.
# Usage: firecrawl-local-healthcheck [port]   (default: $FIRECRAWL_LOCAL_PORT or 3002)
set -u

port="${1:-${FIRECRAWL_LOCAL_PORT:-3002}}"
read_timeout=5

fail() {
  echo "unhealthy: $*" >&2
  exit 1
}

# request METHOD PATH: prints the status code, a newline, then the body.
request() {
  local method=$1 path=$2 line status="" body="" in_body=0
  exec 3<>"/dev/tcp/127.0.0.1/$port" 2>/dev/null || return 1
  printf '%s %s HTTP/1.1\r\nHost: 127.0.0.1:%s\r\nConnection: close\r\n\r\n' \
    "$method" "$path" "$port" >&3
  while IFS= read -r -t "$read_timeout" line <&3 || [ -n "$line" ]; do
    line=${line%$'\r'}
    if [ -z "$status" ]; then
      status=${line#* }
      status=${status%% *}
    elif [ "$in_body" = 0 ] && [ -z "$line" ]; then
      in_body=1
    elif [ "$in_body" = 1 ]; then
      body+="$line"
    fi
    line=""
  done
  exec 3<&- 3>&-
  printf '%s\n%s' "$status" "$body"
}

answer=$(request GET /health) || fail "nothing listens on 127.0.0.1:$port"
status=${answer%%$'\n'*}
body=${answer#*$'\n'}
[ "$status" = 200 ] || fail "/health answered '$status'"
case "$body" in
  *'"engine":"firecrawl-local"'*) ;;
  *) fail "/health is not Firecrawl Local: $body" ;;
esac

answer=$(request OPTIONS /v2/search) || fail "no answer to the cloud check"
status=${answer%%$'\n'*}
body=${answer#*$'\n'}
case "$status:$body" in
  501:*'"code":"CLOUD_ONLY"'*) ;;
  *) fail "cloud hand-off is not off: OPTIONS /v2/search answered '$status' $body" ;;
esac

echo "healthy: firecrawl-local on 127.0.0.1:$port, cloud hand-off off"
