# Client access

Every client shares one bearer. It is not stored: you pipe it into the running
container after each launcher start.

## Load the bearer

The public port starts locked, including `/health`. Pipe a high-entropy
client bearer from a secret source into the running web container. From the folder with
`compose.yaml`:

```
<client secret source> | podman compose exec -T web fw secrets load-mcp
<client secret source> | podman compose exec -T web fw mcp-check --server http://127.0.0.1:9555/mcp
```

- The launcher retains a verifier in memory, sends it only to the live Core and
  keeps it on generation changes.
- A first load is pinned only after the Core acknowledges applying it.
- On a channel failure the public listener locks and the supervisor starts a new
  Core. Retry once the Core is ready.
- Restart the launcher to rotate the bearer. Load it again after a launcher restart.
- Activate a generation with bearer support before starting this launcher.
  An earlier Core will reject its command line.
- The private Core socket still provides a startup health check. Never publish the
  socket.

`fw mcp-check` is described under [the `fw` command](cli.md).

## Send the bearer

Clients send the bearer on every request except `GET /v0/download`. That
request uses the separate HTTP Basic credential in the link returned by
`read_payload`. The credential expires after 10 minutes.

## Behind a TLS proxy

Forward the original Authorization header through a trusted TLS proxy.
Set `FW_MCP_ALLOWED_HOSTS` to any extra
MCP Host values as a comma-separated list of exact names with ports where
needed. Forwarded IP headers grant no access.
