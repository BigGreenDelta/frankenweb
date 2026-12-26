# What Frankenweb is for

Frankenweb gives one person and his agents a way to read the web.
The maintainer tunes the defaults for his own use.

## Goals in priority order

When two goals conflict, the higher one wins.

1. **Protect logins, secrets and spending.**
   Respect access and spending limits. A page can stay unread.
   See the [threat model](SECURITY.md).
2. **Get the real content, and say so when something is missing.**
   A successful HTTP response can still be a login wall or an empty app.
   Check each requested fact. A file list alone cannot establish a
   download count. Keep useful evidence. Explain which facts are missing
   and why recovery stopped. Distinguish a partial answer from a block
   or a missing page.
3. **Keep answers short to save tokens.**
   Let the agent request a section, continue a long page or select
   one attachment.
4. **Keep it simple to run.**
   Use the Compose stack for deployment.
5. **Support more sites.**
   Add a site route only when a generic read misses content someone needs.

See the [chain runner](../src/frankenweb/chains.py)
and the [reading guide](../src/frankenweb/mcp/skills/web/SKILL.md).

## Scope

- Use search for discovery and crawl for known URLs. A site crawl follows
  links within the caller's limits.
- Support saved logins and keep the person in charge of signing in.
- Keep unrestricted site mirroring and automatic attachment downloads
  out of a page read.
- Leave multi-user account management and continuous availability out
  of scope. This is a personal tool.

See the [tool guide](../README.md#the-web-mcp-server) for usage.
