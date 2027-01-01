# Changelog

All notable changes to this project will be documented in this file.

The format follows Keep a Changelog (https://keepachangelog.com/en/1.1.0/) and Semantic Versioning (https://semver.org/spec/v2.0.0.html).

## [0.2.0] - Unreleased

- Add soft/hard idle windows, subscription and handle warmth, and stateful on-demand warnings.
- Re-initialize each generation and optionally restore explicit static file roots and logging level; never replay tool calls.
- Multiplex bounded live requests, remap cancellation, and allowlist child notifications with progress correlation and cache invalidation.
- Bound both framing formats and use non-destructive Windows status checks. Verify across Linux, macOS, and Windows in CI.

## [0.1.1] - 2026-12-31

### Fixed

- Resolve bare Windows executables and launch command shims with space-safe command-line quoting.
- Fail pending requests promptly when child output parsing or process startup fails.
- Isolate client request IDs from internal child requests and reject unsupported server-initiated requests.
- Harden Content-Length framing, configuration validation, status liveness, and state/cache permissions.
- Verify installed wheels from tests copied outside the source checkout.

### Changed

- Single-source the package version and expand CI, repository hygiene checks, and protocol tests.
- Document sandbox environment boundaries and synchronous notification limitations.

## [0.1.0] - 2026-12-31

### Added

- Zero-dependency Python package `mcp-standby-proxy` with console entry point and `python -m mcp_standby_proxy` support.
- Priority-tiered stdio proxy supporting `ondemand` lazy wake with idle reaping (default 240 seconds) and `always_on` mode.
- Disk-backed discovery cache for `initialize`, `tools/list`, `resources/list`, and `prompts/list`, with `_refresh` cache bypass.
- Optional `sandbox_home` environment redirection for `USERPROFILE`, `HOME`, `XDG_CONFIG_HOME`, and `XDG_CACHE_HOME`.
- Support for both newline-delimited JSON and LSP `Content-Length` framing.
- Cross-platform process-tree shutdown (`taskkill /T /F` on Windows, process-group signaling on POSIX).
- Environment and CLI configuration through `MCP_STANDBY_CONFIG`, `MCP_STANDBY_HOME`, `--config`, `--home`, `--server`, `--status`, and `--version`.
- Unit test suite, repository hygiene validator, sanitized example configuration, and cross-OS GitHub Actions CI.
