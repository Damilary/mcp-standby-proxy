# mcp-standby-proxy

A zero-dependency Python stdio proxy that keeps Model Context Protocol (MCP) connections open while letting idle child servers sleep.

## Why I built this

I run dozens of stdio MCP servers across `npx`, `node`, and `uvx`. Leaving every client wired straight to those processes meant dozens of idle daemons stayed alive around the clock, holding gigabytes of RAM and locking files on Windows and macOS even when I had not touched a tool in hours. Several of them also wrote dotfiles and caches straight into `$HOME`.

I wanted something small enough to audit in one sitting, with no third-party dependencies, that sits in front of each server over stdio. It answers discovery requests from a local cache, starts the real child process only when a live call needs it, stops the whole child process tree after an idle window, and can isolate noisy servers inside their own sandboxed home directory.

## How it works

1. Your MCP client launches `mcp-standby-proxy --server <id>` over stdio.
2. `ping` is handled locally. Compatible cached `initialize` and unparameterized discovery responses (`tools/list`, `resources/list`, `prompts/list`) can be served without waking the child. Paginated requests bypass the cache.
3. A live request wakes the configured child. The proxy runs `initialize` and sends `notifications/initialized` exactly once per generation before forwarding application work. `"_refresh": true` in request `params` bypasses cache and restarts an existing child; it is rejected while requests are in flight.
4. The client can use newline-delimited JSON or LSP `Content-Length` framing for the session; child input is newline-delimited JSON. Concurrent requests are correlated by proxy-generated child IDs and responses can arrive out of order.
5. With no in-flight requests, the watchdog applies the server's idle policy. Cached discovery metadata can survive reaping. Closing client stdin ends the proxy session and stops the child; it is not a way to drain outstanding work.

Servers marked `"priority": "always_on"` start immediately and skip idle reaping.

## Requirements

- Python 3.11 or newer
- No runtime dependencies (standard library only)

## Installation

Test `0.2.0` from a source checkout or wheel. Use the package-index pin `mcp-standby-proxy==0.2.0` only after publication; this change does not publish a package or release tag.

Install from a local checkout or built wheel:

```bash
pip install .
```

Or run directly from the source tree with `PYTHONPATH=src`:

```bash
python -m mcp_standby_proxy --help
```

## Configuration

By default, the proxy reads its config and stores state under:

- Windows: `%LOCALAPPDATA%\mcp-standby-proxy\`
- macOS and Linux: `${XDG_STATE_HOME:-~/.local/state}/mcp-standby-proxy/`

Override those locations with environment variables or CLI flags:

| Setting | Environment variable | CLI flag |
| --- | --- | --- |
| Config file path | `MCP_STANDBY_CONFIG` | `--config` |
| State, cache, and sandbox root | `MCP_STANDBY_HOME` | `--home` |

Start from [examples/mcp-standby.example.json](examples/mcp-standby.example.json):

```json
{
  "schema_version": 1,
  "default_idle_seconds": 240,
  "servers": {
    "filesystem": {
      "priority": "ondemand",
      "idle_seconds": 240,
      "sandbox_home": true,
      "command": "npx",
      "args": [
        "-y",
        "@modelcontextprotocol/server-filesystem",
        "/path/to/workspace"
      ]
    },
    "fetch": {
      "priority": "ondemand",
      "idle_seconds": 240,
      "sandbox_home": true,
      "command": "uvx",
      "args": [
        "mcp-server-fetch"
      ]
    },
    "docs": {
      "priority": "always_on",
      "stateful": true,
      "sandbox_home": false,
      "command": "node",
      "args": [
        "/path/to/docs-mcp/index.js"
      ],
      "env": {
        "LOG_LEVEL": "warn"
      }
    }
  }
}
```

### Server fields

| Field | Default | Description |
| --- | --- | --- |
| `command` | required | Executable to launch for the child MCP server. On Windows, `.cmd` and `.bat` shims run through `cmd.exe /d /s /c`. |
| `args` | `[]` | Argument list passed to `command`. |
| `priority` | `"ondemand"` | Use `"ondemand"` for lazy wake and idle sleep, or `"always_on"` to keep the child running for the session. |
| `idle_seconds` | `default_idle_seconds` (`240`) | Backward-compatible soft idle window. |
| `soft_idle_seconds` | `idle_seconds` | Positive seconds of inactivity before reaping an on-demand child unless it has a warm signal. Takes precedence over `idle_seconds`. |
| `hard_idle_seconds` | unset | Optional positive inactivity limit, at least the soft window. Overrides warm signals, never an in-flight request. Not a maximum process age. |
| `stateful` | `false` | Marks state-sensitive servers; `stateful: true` with `ondemand` warns on stderr. Does not itself keep the child alive. |
| `keep_warm` | `false` | Track successful MCP `resources/subscribe` and `resources/unsubscribe` by URI for the current generation. |
| `idle_exempt_methods`, `idle_exempt_tools` | `[]` | Each lists exact names. A matching successful live request or `tools/call` latches warmth for that child generation, supporting private open-handle APIs. |
| `replay_context` | `false` | Accept a client-declared `_standbyReplay` snapshot on `initialize`. |
| `forward_notifications` | `[]` | Explicit allowlist for supported child notifications. |
| `sandbox_home` | `false` | When `true`, creates `<home>/sandboxes/<server_id>` (with `.config` and `.cache`) and redirects `USERPROFILE`, `HOME`, `XDG_CONFIG_HOME`, and `XDG_CACHE_HOME` there. It does not redirect `APPDATA`, `LOCALAPPDATA`, or `XDG_DATA_HOME`. |
| `env` | `{}` | Extra environment variables merged after `sandbox_home` redirection. |
| `cwd` | inherited | Working directory for the child process. |

Server IDs must match `[A-Za-z0-9][A-Za-z0-9_.-]*`, cannot end in a dot, and cannot use Windows reserved device names (including names with extensions) so cache, state, and sandbox paths remain portable and confined.

On POSIX, state, cache, and sandbox directories are created with owner-only permissions, and JSON files are written with owner-only permissions. The `sandbox_home` setting is environment redirection, not an OS security boundary: it does not redirect `APPDATA`, `LOCALAPPDATA`, or `XDG_DATA_HOME`.

Windows `.cmd` and `.bat` commands run through `cmd.exe /d /s /c`. Arguments containing `&`, `|`, `%`, or `^` pass through that command processor and may be interpreted as shell syntax. Do not place untrusted values in such arguments.

## Client wiring

Point an MCP client's stdio entry at the proxy instead of the underlying server binary:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "mcp-standby-proxy",
      "args": ["--server", "filesystem"],
      "env": {
        "MCP_STANDBY_CONFIG": "/path/to/mcp-standby.json",
        "MCP_STANDBY_HOME": "/path/to/mcp-standby-state"
      }
    }
  }
}
```

Check status across every configured server at any time:

```bash
mcp-standby-proxy --status
```

The command prints JSON containing each server's priority, idle timeout, state (`uninitialized`, `standby`, `running`, `sleeping`, `stopped`, or `unknown`), live PID when running, wake count, and whether a discovery cache file exists.

## Stateful sessions and reconnect

Use `always_on` when a server must preserve memory, sockets, locks, subscriptions, or handles across quiet periods. It ignores both idle windows. For on-demand servers, uncached child activity resets the idle clock; local pings, cached responses, and unsolicited child notifications do not. Warmth defers only the soft window. An explicit method/tool trigger stays latched until that child exits or is reset; the proxy cannot infer a proprietary handle's close semantics. With `keep_warm`, an ordered successful unsubscribe clears its tracked URI; ambiguous overlap, unknown unsubscribe outcome, or tracking overflow conservatively keeps the generation warm until a hard timeout or exit. Always set a hard window if warmth must be bounded.

Every fresh child gets a new MCP handshake. A client can opt in to restoring a small, fixed snapshot by setting `replay_context: true` for the server and including this extension in its initial `initialize.params`:

```json
{
  "_standbyReplay": {
    "roots": [{"uri": "file:///path/to/workspace", "name": "workspace"}],
    "logLevel": "warning"
  }
}
```

The proxy keeps the declaration in memory for this client process only. It answers `roots/list` locally from the explicit snapshot (absolute local file URIs only) and, when declared, applies `logging/setLevel` after initialization. If the child does not support or rejects the setting, that wake fails before application traffic. A change in the negotiated protocol on wake requires the client to reconnect. The extension is not forwarded; nonparticipating clients get only the standard re-initialize handshake. The proxy does not advertise upstream sampling, elicitation, or dynamic roots to the child, and it rejects other child requests. The proxy never records or replays tool calls, subscriptions, or arbitrary client requests. Reconnect with a new client process to change the declaration.

## Notifications and concurrency

Opt in by exact notification method: `notifications/tools/list_changed`, `notifications/resources/list_changed`, `notifications/prompts/list_changed`, `notifications/resources/updated`, `notifications/message`, or `notifications/progress`. Only notifications from the current initialized child after the client's `notifications/initialized` are eligible. Progress must match an active client progress token. List-change notices invalidate the matching discovery cache even when forwarding is disabled. Notifications can be dropped under backpressure; do not rely on them as a durable event stream. Child logs and resource notifications can contain server-provided data; opt in only for children you trust.

Up to 32 requests can be in flight. Clients must correlate responses by ID and use distinct simultaneous IDs; `notifications/cancelled` is forwarded for active requests with remapped IDs. Slow responses do not hold up subsequent live requests at the proxy. First wake, handshake, and explicit refresh are serialized startup barriers; a sequential child can still serialize its own work. Requests that time out or lose their child may already have run. A timeout is not a rollback; do not retry a mutation blindly.

## Limitations

- A generic stdio proxy cannot checkpoint child RAM or restore live sockets, external side effects, open handles, or subscriptions after termination. Only server-provided persistence/resume can restore server state. `always_on` avoids idle reaping, not crashes, explicit refresh, or client disconnects.
- Input/output frames and buffering are bounded. Client framing cannot switch mid-session. Keep reading stdout: sustained backpressure can close the child session. Client notifications other than the initialization acknowledgement and active cancellation are not forwarded.
- Because cached `tools/list`, `resources/list`, and `prompts/list` responses persist on disk, tool schema changes on an upgraded server are picked up after sending `"_refresh": true` in request `params` or deleting `<home>/cache/<server_id>.json`.
- Each proxy process manages one configured server ID over stdio, matching how MCP clients launch stdio servers.

## Development

Run the hygiene validator and test suite from the repository root:

```bash
python scripts/check_repo.py
PYTHONPATH=src python -m unittest discover -s tests -v
```

Build source and wheel distributions:

```bash
python -m build
```

## License

MIT License. Created by Abdulrahman Damilare Jimoh under [Veloce Creative](https://github.com/veloce-creative). See [LICENSE](LICENSE) and [NOTICE](NOTICE).
