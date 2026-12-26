# Frankenweb security policy

Frankenweb is a personal web reader for one person and his agents.
Treat fetched content as untrusted. Keep credentials, private page
content and authenticated download links out of public bug reports.

## What must be protected

- **Secrets.** Secrets never touch disk, not even in a temporary file.
  Keep them in memory only. Pass them through stdin, a pipe or a memory
  file descriptor, never through command arguments, environment files,
  Compose files, logs or the cache. The launcher retains a verifier for
  the client bearer (`mcp/access.py`).
- **Saved logins.** Accept session names from tools. Resolve them
  through the session store and keep cookies within their site scope.
  Drop loaded sessions on refresh, token change or site rejection.
  Use the applied session's random scope in cache keys. See
  `sessions/store.py`, `secrets.py` and `cache.py`.
  Never send session cookies to paid, metered or other remote engines
  (`chains.py`). Keep secrets out of engine environments and run workers
  as an unprivileged user (`supervisor.py`, `workers/client.py`).
- **Reading history.** Record one usage row per call. For the target,
  record only the domain. Exclude full URLs, queries, page content
  and cookies from statistics (`stats.py`).
- **Spending limits.** Deny paid and metered calls without a budget.
  Enforce the per-call estimate cap. Reserve credits before spending.
  Going over the daily budget requires the person's approval through
  the client. Deny on missing approval or ledger failure (`guard.py`).
- **Externally reachable handlers.** Require the client bearer on every
  public route except downloads, which check their own expiring credential.
  Keep that credential private for its entire lifetime.
  See `mcp/server.py` and `payloads.py`.
- **Settings and admin access.** Settings has no login. Keep it private.
  Check the request Host against allowed origins and escape external
  values in HTML. Preserve the admin socket's peer identity check.
  See `settings/server.py`, `settings/pages.py` and `admin/api.py`.

## What is outside the threat model

- Isolation between unrelated customers. The client bearer represents
  one principal. Session and payload scopes still matter.
- Short outages during upgrades or recovery. Keep deployment simple.
  Use the exact image digest, check health and restore the previous
  version if the check fails.
- Formal release process. Do not add approval files, deployment journals,
  rehearsals or generated release packages unless the maintainer asks.
