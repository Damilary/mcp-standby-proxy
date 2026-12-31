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
- `sandbox_home` redirects `USERPROFILE`, `HOME`, `XDG_CONFIG_HOME`, and `XDG_CACHE_HOME` to reduce dotfile clutter in your real home directory. It is not an OS security sandbox and does not restrict filesystem, network, or process access.
- Server IDs are validated against `[A-Za-z0-9][A-Za-z0-9_.-]*` to prevent path traversal when creating cache, state, and sandbox directories.
