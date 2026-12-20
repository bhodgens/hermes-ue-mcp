# hermes-ue-mcp

A stdio MCP proxy that flattens the Unreal Engine MCP backend into fast,
circuit-breaker-proof tools for Hermes Agent (and any other MCP-compatible
client).

## The problem

Unreal Engine's MCP server (the `ModelContextProtocol` editor plugin, default
port 8000) exposes only **three top-level meta-tools**:

- `list_toolsets`
- `describe_toolset`
- `call_tool`

Every real action — placing an actor, reading a property, finding assets —
must be invoked through `call_tool` with three exact arguments: a dotted
`toolset_name` (e.g. `editor_toolset.toolsets.scene.SceneTools`), a
`tool_name`, and an `arguments` object matching a strict schema.

This creates three concrete pain points:

1. **Discovery tax.** Every first use of a tool costs 2–3 round trips:
   list toolsets → describe one → format the call. A wrong guess costs a
   minute or more.
2. **Circuit-breaker trap.** A wrong tool name returns `"Tool not found"`.
   Three of those in a row and Hermes parks the server for 60 seconds. There
   is no way to recover early — you wait.
3. **Schema complexity.** A single `find_actors` call needs a nested
   `actor_type: {refPath: "..."}` object, a 64-value `collision_channels`
   enum array, and three required fields even when empty. Models memorize
   these wrong, and each malformed call is another strike against the
   circuit breaker.

## What this proxy does

`hermes-ue-mcp` sits between Hermes and the UE backend and re-exposes the
backend's tools as **7 flat, simple tools** with simplified schemas.

```
Hermes session
  │
  ├── mcp__unreal_mcp__*   (3 raw meta-tools — kept for admin/discovery)
  │
  └── mcp_ue_*             (7 bridge tools — the fast path)
        │
        └── hermes-ue-mcp/server.py   (this proxy, stdio)
              │
              └── HTTP → UE MCP backend (port 8000)
                    │
                    └── UnrealEditor + ModelContextProtocol plugin
```

### The 7 tools

**Tier 1 — curated flat tools (fast, no discovery, ~1.7s per call):**

| Tool | What it does |
|------|--------------|
| `ue_status` | Liveness probe + current level. Always start here. |
| `ue_find_actors(name, tag, actor_type)` | Search actors. Flat string args, not nested refPath objects. |
| `ue_get_properties(object_path, properties?)` | Read UObject properties. refPath as a plain string. |
| `ue_set_properties(object_path, values)` | Write UObject properties. refPath string + JSON-string values. |

**Tier 2 — smart dispatch (uses a cached discovery index):**

| Tool | What it does |
|------|--------------|
| `ue_discover(query?)` | Index all toolsets; search by short name. Slow first run (~minutes). |
| `ue_call(tool, arguments)` | Resolve a short name (`"list_folders"`) → full dotted path → dispatch. |

**Tier 3 — raw passthrough:**

| Tool | What it does |
|------|--------------|
| `ue_raw(toolset, tool, arguments)` | Direct dispatch with full dotted paths. Escape hatch. |

### Key design choices

- **Curated tools use hardcoded toolset paths.** `ue_find_actors` always calls
  `editor_toolset.toolsets.scene.SceneTools.find_actors` — no discovery, no
  name resolution, no guessing. This is why they're fast and never trip the
  circuit breaker.
- **`ue_call` resolves short names.** Instead of remembering
  `editor_toolset.toolsets.asset.AssetTools.list_folders`, you call
  `ue_call("list_folders")`. The bridge resolves it via a cached index. If the
  name is wrong, you get a clean `"no matches"` error — not a circuit-breaker
  trip.
- **Per-call HTTP connection.** Each tool call opens a fresh streamable-http
  session to the backend and closes it. This costs ~1.7s overhead but
  sidesteps a nasty anyio task-group conflict: FastMCP runs each tool in a
  fresh task, which cancels persistent-session background tasks before the
  response arrives. Per-call `async with` inside the tool function satisfies
  anyio's same-task-scope requirement.
- **Graceful degradation.** If the UE editor isn't running, every tool
  returns `{"backend_available": false, "error": "..."}` instead of crashing
  or hanging. The proxy process stays up; the next call auto-retries.

## Net improvement

| | Before (raw meta-tools) | After (this proxy) |
|---|---|---|
| First-use cost | 2–3 discovery round-trips | 1 call |
| Wrong tool name | `"not found"` → 60s circuit breaker | clean `"no matches"` error |
| Schema complexity | nested refPath objects, enum arrays | flat strings |
| Actor search | 5-field strict schema | `ue_find_actors(name="Floor")` |
| Backend down | hang or cryptic error | clear `backend_available: false` |

## Install

### Prerequisites

- A Python 3.11+ environment with the `mcp` and `httpx` packages installed.
  If you use Hermes Agent, its bundled venv already has both:
  ```bash
  ~/.hermes/hermes-agent/venv/bin/python3 -c "import mcp, httpx; print('OK')"
  ```
- An Unreal Editor instance running with the `ModelContextProtocol` plugin
  enabled and its HTTP server listening on port 8000. (Launch with
  `-ModelContextProtocolStartServer` if auto-start is unreliable.)

### Wire into Hermes

Add to `~/.hermes/config.yaml` under `mcp_servers:`:

```yaml
mcp_servers:
  ue:
    command: "/Users/<you>/.hermes/hermes-agent/venv/bin/python3"
    args:
      - "/Users/<you>/git/hermes-ue-mcp/server.py"
    connect_timeout: 30
```

Restart Hermes. Verify:

```bash
hermes mcp test ue
# ✓ Connected
# ✓ Tools discovered: 7
```

The 7 tools are now available as `mcp_ue_<name>` in every session.

### Use with other MCP clients

This is a standard stdio MCP server — it works with any MCP-compatible client
(Claude Desktop, Cursor, etc.), not just Hermes. Point your client at:

```
command: <python-with-mcp-installed>
args:    [<path-to>/hermes-ue-mcp/server.py]
```

## Configuration (environment variables)

| Var | Default | Purpose |
|-----|---------|---------|
| `UE_MCP_URL` | `http://127.0.0.1:8000/mcp` | Backend URL |
| `UE_CONNECT_TIMEOUT` | `10` | Connect timeout (seconds) |
| `UE_CALL_TIMEOUT` | `60` | Per-call timeout (seconds) |
| `UE_BRIDGE_LOG` | `WARNING` | Log level (`DEBUG` / `INFO` / `WARNING`) |

Example with non-default backend port:

```yaml
mcp_servers:
  ue:
    command: "/path/to/python3"
    args: ["/path/to/hermes-ue-mcp/server.py"]
    env:
      UE_MCP_URL: "http://127.0.0.1:8080/mcp"
      UE_BRIDGE_LOG: "INFO"
```

## What it doesn't do

- **No console command execution.** This UE MCP build has no
  `execute_console_command` tool in `EditorAppToolset`. Console access is via
  the SlateInspector UI path (see the `ue5-mcp-development` Hermes skill).
- **Discovery is still slow** (~minutes for all 68 toolsets) — but it's now
  opt-in via `ue_discover`, never triggered by the common Tier 1 tools.
- **It coexists with the raw server.** Keep the original `unreal-mcp` HTTP
  entry registered in Hermes for admin/discovery. This proxy is the fast path;
  the raw server is the fallback.

## Testing standalone

```bash
# Boot the server and send raw JSON-RPC over stdio:
python3 server.py

# Or probe it from Python (requires mcp package):
python3 -c "
import asyncio
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client, StdioServerParameters

async def main():
    params = StdioServerParameters(command='python3', args=['server.py'])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            result = await s.call_tool('ue_status', {})
            print(result.content[0].text)

asyncio.run(main())
"
```

## License

MIT
[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](https://github.com/the-shop/mitnc/blob/main/LICENSE)
