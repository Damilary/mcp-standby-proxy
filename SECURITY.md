# Security policy

## Supported versions

Security fixes are applied to the latest release on `main` (`0.1.x`).

## Reporting a vulnerability

Please do not open a public issue for security vulnerabilities.

Instead, report privately through GitHub Security Advisories:
https://github.com/Damilary/mcp-standby-proxy/security/advisories/new

Include:

- A description of the issue and potential impact
- Steps to reproduce or a minimal proof of concept
- Your operating system and Python version

## Scope notes

- `mcp-standby-proxy` executes commands defined in your local `mcp-standby.json` config file. Treat that config file with the same permissions you give your MCP client configuration.
- `sandbox_home` redirects `USERPROFILE`, `HOME`, `XDG_CONFIG_HOME`, and `XDG_CACHE_HOME` to reduce dotfile clutter in your real home directory. It does not redirect `APPDATA`, `LOCALAPPDATA`, or `XDG_DATA_HOME`. It is not an OS security sandbox and does not restrict filesystem, network, or process access.
- Windows `.cmd` and `.bat` commands execute through `cmd.exe /d /s /c`. Arguments containing `&`, `|`, `%`, or `^` pass through the command processor and may be interpreted as shell syntax. Avoid passing untrusted values in such arguments.
- Server IDs are validated against `[A-Za-z0-9][A-Za-z0-9_.-]*`, cannot end in a dot, and reject Windows reserved device names to prevent path traversal and cross-platform path ambiguity when creating cache, state, and sandbox directories.
- On POSIX, created state, cache, and sandbox directories use mode `0o700`, and JSON state/cache files use mode `0o600`.
- Child notifications are opt-in and may contain child-provided data. Static replay roots disclose local paths to the configured child; do not opt in for an untrusted child. The proxy never relays child sampling or elicitation requests and does not replay tool calls after errors or restarts.
