# Running the stack

```
mkdir -p frankenweb
cd frankenweb
curl -fLO https://github.com/BigGreenDelta/frankenweb/releases/latest/download/compose.yaml
mkdir -p local
podman compose up -d        # or docker compose
```

The one file is attached to each release, and nothing else from the repository is needed.
Below, "the Frankenweb folder" is the folder with `compose.yaml` in it. Run every `compose`
command there.

`engines-sync` fills the store for the lock in use, then `web` starts the launcher on
port 9555, published on 127.0.0.1 only (`FW_BIND` widens it; do that only behind
something that authenticates callers, since `/v0/fetch` fetches any URL). `FW_PORT`
moves the published port.

The public port starts locked. Load a client bearer next: see [Client access](access.md).

## Use the published image

Compose runs `ghcr.io/biggreendelta/frankenweb:latest`, the newest
[release](https://github.com/BigGreenDelta/frankenweb/releases), for Linux x64. `FW_IMAGE`
names another image. Put it in a `.env` file in the Frankenweb folder, so that every
`compose` command sees it.

### Update

This is for the newest release. With a fixed version, follow
[Stay on one version](#stay-on-one-version) with the new number. With your own build, run
`git pull` and then [build it again](#build-the-image-yourself). To go back to the newest
release, remove the `FW_IMAGE` line from `.env` first, and in a clone that is on a version tag
also run `git checkout main`.

In the Frankenweb folder:

```
curl -fLO https://github.com/BigGreenDelta/frankenweb/releases/latest/download/compose.yaml
podman compose pull
podman compose run --rm engines-sync fw engines sync --locked --activate
podman compose up -d --force-recreate
```

The first line replaces `compose.yaml` with the newest one, so keep your own settings in
the override file, not in it. If you run it from a clone of the repository, use `git pull` as
the first line. The third line builds the engines of the new version and makes them live, and
the last one restarts the router with them. `pull` and a plain `up` are not enough: the new
image would keep running the old core.

The router keeps the [client bearer](access.md) and the
[1Password Connect token](sessions.md#connect-the-router-to-1password) in memory only, so
load both again afterwards (the token only if you use one).

With a `local/compose.override.yaml`, add `-f compose.yaml -f local/compose.override.yaml`
after `compose` in each of these commands, and in those of the next two sections. Without it
your settings are lost until the next start that names both files.

### Stay on one version

Get the compose file of that version, so that the two match. In the Frankenweb folder:

```
curl -fLO https://github.com/BigGreenDelta/frankenweb/releases/download/v0.4.0/compose.yaml
```

Releases before 0.4.0 have no file attached. Take theirs from the tag, for example
`https://raw.githubusercontent.com/BigGreenDelta/frankenweb/v0.2.1/deploy/compose.yaml`.
In a clone of the repository, run `git fetch --tags` and `git checkout v0.4.0` instead.

Set this line in `.env` in the same folder, and keep the other lines of the file:

```
FW_IMAGE=ghcr.io/biggreendelta/frankenweb:0.4.0
```

Then:

```
mkdir -p local
podman compose run --rm engines-sync fw engines sync --locked --activate
podman compose up -d --force-recreate
```

This works for a fresh clone and for an install that already ran, where a plain `up -d`
would keep the old core running. Load the bearer and the token as after an update.

Each release also names its image by digest, which never changes. To move to another
version, get its compose file, change that line, and run the same commands.

### Build the image yourself

This needs a clone of the repository. If you already have one, skip the first two lines and
run the rest from its root:

```
git clone https://github.com/BigGreenDelta/frankenweb.git frankenweb-src
cd frankenweb-src
podman build -t localhost/frankenweb:dev -f deploy/Containerfile .
```

The clone's `deploy/` is now your Frankenweb folder: its `compose.yaml` matches what you
built. If you already run Frankenweb from another folder, move its `.env` and `local/` there.
Set this line in `deploy/.env`, and keep the other lines of the file:

```
FW_IMAGE=localhost/frankenweb:dev
```

Then:

```
cd deploy
mkdir -p local
podman compose run --rm engines-sync fw engines sync --locked --activate
podman compose up -d --force-recreate
```

A plain `up -d` would keep the old core running on an install that already ran. After a new
build, run the last two commands again. Load the bearer and the token as after an update.
To publish an image and run it by digest, see [Release image](deploy-pc-build.md).

## Local overrides

Put your own overrides in `local/` in the Frankenweb folder (`engines.local.toml`,
`engines.local.lock`, `compose.override.yaml`). In a clone, git ignores that folder.
`chains.local.toml` goes there too: it changes the reading order, site rules, cache
times, pacing and the spending budget from [chains.toml](../chains.toml).

Compose does not load `local/compose.override.yaml` by itself. Name both files, from
the Frankenweb folder, in every `compose` command:

```
podman compose -f compose.yaml -f local/compose.override.yaml up -d
```

## Engines

Docling reads PDFs and DOCX files on the CPU. Locked sync installs it with the
core. [Firecrawl Local](../engines/firecrawl-local/README.md#using-it-in-the-stack)
is an optional free fallback and handles other Office formats. See
[document conversion](documents.md) for checks and limits.

The optional searxncrawl worker runs in a separate environment when enabled.
It can also fetch pages if selected in the local browser step.

## VPN exit

A page that was blocked or failed to load can get one more try through a VPN. The router
is not a VPN client: it sends that one read through a proxy that your VPN offers (`http`,
`https`, `socks5` or `socks5h`). Set `FETCH_VPN_PROXY` for the `web` service in
[`local/compose.override.yaml`](#local-overrides):

```yaml
services:
  web:
    environment:
      FETCH_VPN_PROXY: socks5h://vpn.example:1080
```

The address must be reachable from inside the container. The step is a plain HTTP read
that runs after the direct ones, and only when one of them was blocked or failed (a dropped
connection counts too). Without the setting it is skipped. A result that came this way says `"step": "vpn"` in `engine`.

A password in the proxy URL would sit in that file in plain text, so prefer a proxy on
your own network that needs none.

## Search

Set the nonsecret `SEARXNG_URL` to the service base URL with JSON search
enabled. Search uses that free remote service. You.com is unavailable.

## The settings site

`settings` serves the settings and stats site on port 9561 (`FW_SETTINGS_PORT`),
published on 127.0.0.1 only.

- **It has no login yet**, so widen it (`FW_SETTINGS_BIND`) only to the local network,
  behind a firewall rule for the local subnet.
- List the origins browsers use for it in `FW_SETTINGS_ORIGINS` (for example
  `http://192.0.2.10:9561`).
- It runs as its own uid (`FW_SETTINGS_UID`, default 61561) and reads everything from
  the launcher's internal admin API, a unix socket in the `admin` volume that only that
  uid may connect to. The admin API has no TCP port.

### Tell clients where it is

Set `FW_SETTINGS_URL` for the `web` service to advertise the settings page URL
that desktop clients can reach, for example `http://192.0.2.10:9561`.
Use an absolute HTTP(S) URL without credentials, a query, or a fragment.
Leave it unset to omit the link. The URL is independent of the settings
site's bind address and allowed origins.

Try asking your desktop agent, "Open the frankenweb settings page in my browser."
The link is in MCP server metadata and initialize instructions. Clients that
only see tools can read it in the `crawl` description via `tools/list`.
Clients without browser controls can show the link for you to open.
