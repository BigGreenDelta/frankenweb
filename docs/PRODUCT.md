# What Frankenweb is for

Frankenweb gives one person and his agents a way to read the web.
An agent can find a page, read it, and tell what evidence is still missing.
The maintainer tunes the defaults for his own use.

## What matters on a read, in order

1. Respect access and spending limits. A page can stay unread.
   See the [threat model](SECURITY.md).
2. Get the actual content. A successful HTTP response can still be a
   login wall or an empty app. If the caller needs specific facts,
   check each one. A file list alone cannot establish a download count.
3. Preserve useful evidence when a read falls short. Mark missing
   required facts and explain why recovery stopped. Let the agent
   distinguish a partial answer from a block or a missing page.
4. Send only as much as the agent needs. Let it ask for a section,
   continue a long page or select one attachment.

These decisions show up in [the chain runner](../src/frankenweb/chains.py)
and the [reading guide](../src/frankenweb/mcp/skills/web/SKILL.md).

## Scope

- Use search for discovery and crawl for known URLs. A site crawl follows
  links within the caller's limits.
- Support saved logins and specialist readers where a generic read misses
  useful content. Keep the person in charge of signing in.
- Keep unrestricted site mirroring and automatic attachment downloads
  out of a page read.
- Leave multi-user account management and continuous availability out
  of scope. This is a personal tool.

See the [tool guide](../README.md#the-web-mcp-server) for usage.
