# Auth

## How it works

**Stdio transport:** full trust, no token required. If you're running `data-gateway-mcp` in stdio mode (the default for Claude Code / Claude Desktop), the OS-level trust boundary is sufficient — only your local process can reach the pipe.

**HTTP transport:** bearer auth is *optional* by default (so local clients keep working), and *required* when you set `MCP_AUTH_REQUIRED=true`. Always set this before exposing the gateway off localhost (Tailscale, VPN, etc.).

## Token issuance

There's no provisioning CLI yet — tokens are managed manually.

```python
import secrets, hashlib

token = secrets.token_hex(32)
token_hash = hashlib.sha256(token.encode()).hexdigest()[:32]

print("token:", token)   # give to the agent — store it in your secrets manager
print("hash: ", token_hash)  # put in agents.json
```

## `agents.json`

Default location: `~/.config/data-gateway/agents.json` (hardcoded — see `auth.py:DEFAULT_REGISTRY_PATH`). Custom-path override via env var is a backlog item.

```json
{
  "agents": [
    {
      "name": "my-agent",
      "token_hash": "abcd1234...",
      "scopes": ["read:source.*", "meta:*"]
    },
    {
      "name": "readonly-agent",
      "token_hash": "efgh5678...",
      "scopes": ["read:source.hn.top", "read:source.github.releases"]
    }
  ]
}
```

## Scope reference

| Scope | What it grants |
|---|---|
| `read:source.<name>` | `recent`, `search`, `fresh_pull`, `resolve`, `resources/read` for that specific source |
| `read:source.*` | All non-meta sources |
| `subscribe:source.<name>` | `resources/subscribe` for that source |
| `subscribe:source.*` | All non-meta sources |
| `meta:*` | `gateway.health`, `gateway.metrics` |
| `write:action.<name>` | Future write actions (not yet enforced) |

Wildcards are segment-boundary only: `read:source.fin.*` matches `read:source.fin.earnings` but `read:source.fin*` does not (rejected at the matcher layer to prevent accidental over-grant).

## Stdio vs HTTP identity

| Context | `MCP_AUTH_REQUIRED` | Result |
|---|---|---|
| stdio (any) | any | `local` identity, full scopes |
| HTTP, no header | false (default) | `local` identity, full scopes |
| HTTP, no header | true | Error: `missing_token` |
| HTTP, valid token | any | Agent identity from `agents.json` |
| HTTP, invalid token | any | Error: `invalid_token` |

## Tailscale / remote exposure

1. Set `MCP_HOST=0.0.0.0` (or your Tailscale IP) in the plist.
2. Set `MCP_AUTH_REQUIRED=true`.
3. Provision `agents.json` with at least one agent entry.
4. Gateway refuses to start with `MCP_HOST` off localhost and `MCP_AUTH_REQUIRED` not set — this is a hard guard, not a warning.

## Credential reload

SIGHUP currently reloads only the source-credential CredBox (`credbox.py`); reloading `agents.json` on SIGHUP is a backlog item. To revoke or add an agent today, restart the gateway:

```bash
# After editing agents.json:
launchctl kickstart -k gui/$(id -u)/com.datagateway.mcp
```
