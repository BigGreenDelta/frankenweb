---
name: login
description: Guide a person through capturing or refreshing a named site session.
---

Ask which supported site to use, then confirm the vault and item with the
person. They can list names locally with `uv run site-login vaults` and
`uv run site-login items --vault VAULT`. Confirm before creating or replacing
anything. Have the person run `uv run site-login --site SITE --vault VAULT
--item ITEM` on their own desktop and complete login themselves.

Only the reference belongs in local session configuration. Never request or
paste cookies, passwords, tokens or browser state. Check site_sessions for
the configured name and pass that name as storage_state to crawl. Check
warnings for an expired session before using the result.
