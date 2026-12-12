#!/bin/sh
# Start Firecrawl Local with its cloud hand-off off, no browser, on loopback only.
#
# Firecrawl Local's default (FIRECRAWL_CLOUD=auto) re-sends blocked pages to
# Firecrawl cloud with any key it finds. So:
# - a FIRECRAWL_API_KEY in the environment is refused: the container does not start;
# - the binary gets an environment built from an allowlist, with FIRECRAWL_CLOUD=off
#   and FIRECRAWL_LOCAL_BROWSER=never forced, whatever the caller set;
# - API URLs, saved logins, tokens and proxy settings never reach it.
#
# Environment read here:
#   FIRECRAWL_LOCAL_PORT  loopback port to listen on (default 3002)
# Arguments accepted:
#   --allow-private       let callers scrape private-network targets (tests only)
set -eu

bin="${FIRECRAWL_LOCAL_ENTRYPOINT_BIN:-/usr/local/bin/firecrawl-local}"
port="${FIRECRAWL_LOCAL_PORT:-3002}"

refuse() {
  echo "firecrawl-local-entrypoint: refusing to start: $*" >&2
  exit 64
}

# Set at all counts, even empty: whoever set it expected a cloud key to be used.
if [ -n "${FIRECRAWL_API_KEY+set}" ]; then
  refuse "FIRECRAWL_API_KEY is present. This engine never talks to Firecrawl cloud; remove the key."
fi

case "$port" in
  '' | *[!0-9]*) refuse "FIRECRAWL_LOCAL_PORT must be a number, got '$port'" ;;
esac
if [ "${#port}" -gt 5 ] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
  refuse "FIRECRAWL_LOCAL_PORT must be 1-65535, got '$port'"
fi

extra=""
for arg in "$@"; do
  case "$arg" in
    --allow-private) extra="--allow-private" ;;
    *) refuse "unknown argument '$arg' (only --allow-private is accepted)" ;;
  esac
done

home="${HOME:-/home/firecrawl}"

# shellcheck disable=SC2086 # $extra is empty or one fixed flag
exec env -i \
  PATH=/usr/local/bin:/usr/bin:/bin \
  HOME="$home" \
  TMPDIR=/tmp \
  LANG=C.UTF-8 \
  SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
  FIRECRAWL_CLOUD=off \
  FIRECRAWL_LOCAL_BROWSER=never \
  FIRECRAWL_LOCAL_HOME="$home/.firecrawl-local" \
  FIRECRAWL_CLI_CREDENTIALS="$home/.firecrawl-local/no-login.json" \
  "$bin" --browser never serve --host 127.0.0.1 --port "$port" $extra
