# Logged-in sessions

Some pages are only complete for a signed-in visitor. You sign in once on your
desktop, the login is saved in 1Password, and the router reads it from there into
memory. It is optional, with two exceptions.

The [API keys](#per-site) for eBay, Thingiverse, CPC and Farnell UK are read from
1Password too.

AliExpress pages are refused while the router cannot tell whether a login is saved.
Without 1Password, turn saved logins off in `local/compose.override.yaml` to
read those pages logged out, then start the stack
[with that file](running.md#local-overrides):

```yaml
services:
  web:
    environment:
      SITE_SESSIONS: none
```

- [Connect the router to 1Password](#connect-the-router-to-1password)
- [Save a login from your desktop](#save-a-login-from-your-desktop)
- [Refresh and check](#refresh-and-check)
- [Per site](#per-site)
- [Export with crawl-capture](#export-with-crawl-capture)

## Connect the router to 1Password

Logged-in sessions are read from a 1Password Connect server, never through a
service account. Set `FW_OP_CONNECT_HOST` on the `web` service to the server's
`https://` URL (anything else turns Connect off) and pipe the Connect token into
the launcher after a restart, from the folder with `compose.yaml`:

```
<your secret source> | podman compose exec -T web fw secrets load
podman compose exec -T web fw secrets status --check
```

`fw secrets load` takes the Connect token alone and refuses a service account token.

`op read` and `op item get --format json` run op in Connect mode; the session
inventory and `status --check` use the Connect REST API (`/v1/vaults`, then the
vault's items). Every call has a 10-second limit, and a failed call fails at once
with the reason: there is no other account to fall back to. A route that needs a
session it cannot read (AliExpress) stops with that reason instead of loading the
page logged out. Connect can lag a login saved moments ago by a few seconds.
`fw secrets status` shows `connect` (`off`, `missing`, `loaded`); `--quiet` exits
3 when locked and 4 when Connect is `off`.

Do not go back to #151 or older with `fw engines use`: those generations read
secrets the old way and every logged-in read fails. Roll forward instead;
current and previous are safe.

### The 1Password program

The image does not contain `op`, the 1Password command line program, because it is closed
source. When `FW_OP_CONNECT_HOST` is set, the launcher downloads a pinned version from
1Password on the first start (16 MB), checks it against a fixed SHA-256 and keeps it in the
store volume. Later starts check that file and download nothing. Without that setting it is
never downloaded.

The router waits up to 20 seconds for it, then starts anyway and tries again every minute.
Until it is there, saved logins cannot be read; the launcher log says
`1Password CLI not ready` with the reason. The container needs to reach
`cache.agilebits.com` for this. Only root can change the file, and it runs as a user of
its own.

### The session inventory

The session inventory is read as soon as the token loads. A failed read is
logged as `session inventory unavailable: <reason>` (an HTTP status or an error
type, never a body) and retried after 30, 60 and 120 seconds, then every 5
minutes until it works. A request for a site whose session is still unknown also
reads it again, at most once a minute, so no manual `site_sessions refresh=true`
is needed after Connect comes back. A good read logs
`session inventory read: <n> saved sites`.

## Save a login from your desktop

With Playwright Chromium, a memory-backed temporary filesystem and desktop
1Password access, use `uv run site-login vaults` and
`uv run site-login items --vault VAULT` to choose the destination. Run
`uv run site-login --site SITE --vault VAULT --item ITEM` to sign in manually
and create or update a concealed field.

For automatic discovery, save to
`web-sessions` with the site's default item title (such as `Amazon session`)
and field `storage_state`. Leave `SITE_SESSIONS` unset or set it to `auto`.
The router lists the vault after startup when the token is available. On
failure it retries after 30, 60 and 120 seconds, then every five minutes
until the inventory read succeeds.

For custom references, use `SITE_SESSIONS` with a comma-separated list of
`site=op://...` pairs or set the reference in local chain configuration.

The [login skill](../src/frankenweb/mcp/skills/login/SKILL.md) walks an agent through
the same steps, one question at a time. The router serves it as an MCP resource.

## Refresh and check

After saving a login, call `site_sessions` with `{"refresh": true, "site": "amazon"}`
using the site you saved. An accepted refresh lists the vault and clears
the in-memory sessions. It verifies the named site with one read if found.
Omit `site` to list the vault without reading any cookies. Crawls keep a
read session in memory until refresh, token change, or rejection by the site.
Explicit refreshes are limited to one every 60 seconds. The tool reports
`retry_after_s` when the cooldown applies. A plain status call makes no
1Password requests. The MCP `storage_state` argument takes a session name only.

## Per site

**eBay.** Use `/web:login ebay` for eBay UK and US. Save the login as `eBay session`
in the `web-sessions` vault. In the capture browser, sign in on both sites
before pressing Enter in the terminal.

**MakerWorld.** Use `/web:login makerworld` and save the login as `MakerWorld session` in
`web-sessions`. Add the printed reference to the router's `chains.local.toml`
as `[session.makerworld]` with its `ref` set to that value.

**eBay API key.** Listings, variations and search use the eBay Browse API. Create an
API Credential item titled `eBay API (frankenweb)` in the `web-sessions` vault, with
the App ID (Client ID) of a production keyset in `username` and its Cert ID (Client
Secret) in `credential`. Sold results use the saved login instead.

**Thingiverse token.** Save an API token from your Thingiverse app in the `credential`
field of an item titled `Thingiverse API` in the `web-sessions` vault.

**CPC and Farnell UK** use an API key, not a login. Set `FW_ELEMENT14_REF` to the secret
reference for the element14 Product Search API key. The core reads the key through its
existing secret pipe. Never put the key itself in the environment. Use
`/search?st=fuse&page=2&pageSize=25` to request another page. The
[API terms](https://partner.element14.com/terms) prohibit caching results.

## Export with crawl-capture

`uv run crawl-capture --help` lists the export options. Select the site
with `--site` or an HTTPS `--start-url`. Use `--output op://VAULT/ITEM/FIELD`
or a dedicated pipe such as `--output fd:3`. Files are refused. Export keeps
only live cookies within the site scope. CDP attachment requires a local
browser endpoint and an explicit context choice if more than one is open.
