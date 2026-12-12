#!/bin/sh
# Start Firecrawl Local with its cloud hand-off off, no browser, on loopback only.
#
# This script is the only supported way to start the binary: in the image it is
# the ENTRYPOINT, and in the engine store it is the server argv (see README.md).
# Firecrawl Local's default (FIRECRAWL_CLOUD unset or auto) re-sends blocked pages
# to Firecrawl cloud with any key it finds. So:
# - a FIRECRAWL_API_KEY in the environment is refused: nothing starts;
# - the binary gets a fixed environment: FIRECRAWL_CLOUD=off and
#   FIRECRAWL_LOCAL_BROWSER=never, no saved login, no HOME of the caller's;
#   API URLs, tokens and proxy settings never reach it;
# - it listens on 127.0.0.1 only.
#
# The binary is the file `firecrawl-local` next to this script.
#
# Inputs, nothing else is read:
#   --port <N>            loopback port (default: $FIRECRAWL_LOCAL_PORT, else 3002)
#   --allow-private       let callers scrape private-network targets (tests only)
#   FIRECRAWL_LOCAL_PORT  loopback port when --port is not given
set -eu
PATH=/usr/local/bin:/usr/bin:/bin
export PATH

refuse() {
  echo "firecrawl-local-entrypoint: refusing to start: $*" >&2
  exit 64
}

# Set at all counts, even empty: whoever set it expected a cloud key to be used.
if [ -n "${FIRECRAWL_API_KEY+set}" ]; then
  refuse "FIRECRAWL_API_KEY is present. This engine never talks to Firecrawl cloud; remove the key."
fi

case "$0" in
  */*) here=${0%/*} ;;
  *) here=. ;;
esac
bin="$here/firecrawl-local"

port="${FIRECRAWL_LOCAL_PORT:-3002}"
extra=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --allow-private) extra="--allow-private" ;;
    --port)
      [ "$#" -ge 2 ] || refuse "--port needs a value"
      port=$2
      shift
      ;;
    *) refuse "unknown argument '$1' (only --port <N> and --allow-private are accepted)" ;;
  esac
  shift
done

case "$port" in
  '' | *[!0-9]*) refuse "the port must be a number, got '$port'" ;;
esac
if [ "${#port}" -gt 5 ] || [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
  refuse "the port must be 1-65535, got '$port'"
fi

[ -x "$bin" ] || refuse "no executable firecrawl-local next to this script ($bin)"

# HOME and the Firecrawl Local folders point at a path that does not exist: no
# saved login can be read and no install ID can be written.
home=/nonexistent/firecrawl-local

# shellcheck disable=SC2086 # $extra is empty or one fixed flag
exec /usr/bin/env -i \
  PATH=/usr/local/bin:/usr/bin:/bin \
  HOME="$home" \
  TMPDIR=/tmp \
  LANG=C.UTF-8 \
  SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
  FIRECRAWL_CLOUD=off \
  FIRECRAWL_LOCAL_BROWSER=never \
  FIRECRAWL_LOCAL_HOME="$home" \
  FIRECRAWL_CLI_CREDENTIALS="$home/no-login.json" \
  "$bin" --browser never serve --host 127.0.0.1 --port "$port" $extra
