# mcp-standby-proxy

A zero-dependency Python stdio proxy that keeps Model Context Protocol (MCP) connections open while letting idle child servers sleep.

## Why I built this

I run dozens of stdio MCP servers across `npx`, `node`, and `uvx`. Leaving every client wired straight to those processes meant dozens of idle daemons stayed alive around the clock, holding gigabytes of RAM and locking files on Windows and macOS even when I had not touched a tool in hours. Several of them also wrote dotfiles and caches straight into `$HOME`.

I wanted something small enough to audit in one sitting, with no third-party dependencies, that sits in front of each server over stdio. It answers discovery requests from a local cache, starts the real child process only when a live call needs it, stops the whole child process tree after an idle window, and can isolate noisy servers inside their own sandboxed home directory.

## How it works

1. Your MCP client launches `mcp-standby-proxy --server <id>` over stdio.
2. While the server is cold, `ping` returns immediately and cached `initialize`, `tools/list`, `resources/list`, and `prompts/list` responses come back from disk without spawning a child process.
3. On the first non-cached call (such as `tools/call`) or when a request includes `"_refresh": true` in `params`, the proxy spawns the configured command, performs an internal `initialize` handshake, sends `notifications/initialized`, caches the initialize response, and forwards the call.
4. Both newline-delimited JSON and LSP `Content-Length` framed JSON-RPC messages are supported.
5. After `idle_seconds` with no in-flight requests, a background watchdog terminates the child process tree (`taskkill /T /F` on Windows, process-group `SIGTERM`/`SIGKILL` on POSIX). Cached metadata stays on disk so later discovery still avoids waking the server.
6. Closing the client's stdin stops the child process tree cleanly and updates the server state file to `stopped`.

Servers marked `"priority": "always_on"` start immediately and skip idle reaping.

## Requirements

- Python 3.11 or newer
- No runtime dependencies (standard library only)

## Installation

This PR targets package version `0.1.1`. Pin `mcp-standby-proxy==0.1.1` after the v0.1.1 release is published; this PR does not create a tag or release.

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
      "idle_seconds": 0,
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
| `idle_seconds` | `default_idle_seconds` (`240`) | Positive inactivity period before stopping an idle on-demand child. Use `priority: "always_on"` to disable idle reaping. |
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

## Limitations

- Request forwarding is synchronous and has head-of-line blocking: one slow child response holds later requests on the same stdio channel. Non-initialization client notifications are currently dropped. Async multiplexing is deferred to `0.2.0`.
- On-demand servers lose in-memory session state when reaped for inactivity. Set `priority` to `"always_on"` or `idle_seconds` to `0` for servers that must keep open sockets or in-memory state between infrequent calls.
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
