"""Public repository hygiene and sanitization validator for mcp-standby-proxy."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]

REQUIRED_FILES = (
    ".github/workflows/ci.yml",
    ".gitignore",
    "CHANGELOG.md",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "NOTICE",
    "README.md",
    "SECURITY.md",
    "examples/mcp-standby.example.json",
    "pyproject.toml",
    "scripts/check_repo.py",
    "src/mcp_standby_proxy/__init__.py",
    "src/mcp_standby_proxy/_version.py",
    "src/mcp_standby_proxy/__main__.py",
    "src/mcp_standby_proxy/proxy.py",
    "tests/test_proxy.py",
)

SKIP_DIRS = {".git", ".test-venv", ".venv", "__pycache__", "build", "dist", "venv"}
SKIP_SUFFIXES = {".pyc", ".pyo", ".whl", ".gz", ".zip", ".png", ".jpg", ".ico"}

# Join fragments so this validator does not contain literal banned tokens.
BANNED_TERMS = (
    "matrix" + "-workstation",
    "anti" + "gravity",
    "her" + "mes",
    "co" + "dex",
    "google" + "-power",
    "matrix-mcp" + "-standby",
    ".run" + "time/",
    ".run" + "time\\",
    "work" + "spaces/",
    "work" + "spaces\\",
)

BANNED_PATTERNS = (
    ("windows user path", re.compile(r"[A-Za-z]:[\\/]" + "Users" + r"[\\/]", re.IGNORECASE)),
    ("macos user path", re.compile(r"(?<![A-Za-z0-9_])/" + "Users" + r"/")),
    ("raw user segment", re.compile(r"[\\/]" + "USER" + r"[\\/]")),
    ("task id", re.compile(r"\bt_[a-f0-9]{6,}\b")),
    ("github oauth token", re.compile(r"\b(?:gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("openai key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("google api key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("aws access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private key block", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")),
)

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "]"
)


def iter_repo_files(root: Path):
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        yield path, rel


def _positive_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value > 0
    )


def _validate_example_config(example: object) -> list[str]:
    issues: list[str] = []
    if not isinstance(example, dict):
        return ["example config must be a JSON object"]
    schema_version = example.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        issues.append("example schema_version must equal integer 1")
    if not _positive_number(example.get("default_idle_seconds")):
        issues.append("example default_idle_seconds must be a positive number")
    servers = example.get("servers")
    if not isinstance(servers, dict) or not servers:
        return issues + ["example servers must be a non-empty object"]
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    server_id_re = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
    for sid, cfg in servers.items():
        if (
            not isinstance(sid, str)
            or not server_id_re.fullmatch(sid)
            or sid.endswith(".")
            or sid.split(".", 1)[0].upper() in reserved
        ):
            issues.append(f"example server id is invalid: {sid!r}")
        if not isinstance(cfg, dict):
            issues.append(f"example server {sid!r} must be an object")
            continue
        if cfg.get("priority", "ondemand") not in ("always_on", "ondemand"):
            issues.append(f"example server {sid!r} priority is invalid")
        if not isinstance(cfg.get("command"), str) or not cfg["command"].strip():
            issues.append(f"example server {sid!r} command must be a non-empty string")
        args = cfg.get("args", [])
        if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
            issues.append(f"example server {sid!r} args must be a list of strings")
        if "idle_seconds" in cfg and not _positive_number(cfg["idle_seconds"]):
            issues.append(f"example server {sid!r} idle_seconds must be a positive number")
        if "sandbox_home" in cfg and not isinstance(cfg["sandbox_home"], bool):
            issues.append(f"example server {sid!r} sandbox_home must be a boolean")
        env = cfg.get("env", {})
        if not isinstance(env, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in env.items()
        ):
            issues.append(f"example server {sid!r} env must map strings to strings")
        if "cwd" in cfg and not isinstance(cfg["cwd"], str):
            issues.append(f"example server {sid!r} cwd must be a string")
    return issues


def _check_markdown_links(root: Path, rel: Path, text: str) -> list[str]:
    errors: list[str] = []
    root_resolved = root.resolve()
    pattern = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
    for match in pattern.finditer(text):
        destination = match.group(1).strip()
        if destination.startswith("<") and ">" in destination:
            destination = destination[1:destination.index(">")]
        else:
            destination = destination.split(maxsplit=1)[0]
        parsed = urlsplit(destination)
        if parsed.scheme or parsed.netloc or destination.startswith("#"):
            continue
        relative_target = unquote(parsed.path)
        if not relative_target:
            continue
        target = (root / rel.parent / relative_target).resolve()
        try:
            target.relative_to(root_resolved)
        except ValueError:
            errors.append(f"{rel.as_posix()}: relative Markdown link escapes repository: {destination}")
            continue
        if not target.exists():
            errors.append(f"{rel.as_posix()}: broken relative Markdown link: {destination}")
    return errors


def check_repo(root: Path = ROOT) -> list[str]:
    errors: list[str] = []

    for rel_str in REQUIRED_FILES:
        if not (root / rel_str).is_file():
            errors.append(f"missing required file: {rel_str}")

    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if path.is_symlink():
            errors.append(f"symlink is not permitted: {rel.as_posix()}")
            continue
        if not path.is_file():
            continue
        name = path.name.lower()
        if name == ".env" or name.startswith(".env."):
            errors.append(f"sensitive filename is not permitted: {path.relative_to(root).as_posix()}")
        if path.suffix.lower() in {".pem", ".key"}:
            errors.append(f"sensitive filename is not permitted: {path.relative_to(root).as_posix()}")

    pyproject_path = root / "pyproject.toml"
    if pyproject_path.is_file():
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        project = data.get("project", {})
        deps = project.get("dependencies", None)
        if deps != []:
            errors.append(f"pyproject.toml must declare zero runtime dependencies, got {deps!r}")
        version_source = (
            data.get("tool", {})
            .get("setuptools", {})
            .get("dynamic", {})
            .get("version", {})
            .get("attr")
        )
        expected_source = "mcp_standby_proxy._version.VERSION"
        if "version" not in project.get("dynamic", []) or version_source != expected_source:
            errors.append("pyproject.toml must source its dynamic version from mcp_standby_proxy._version.VERSION")
        version_path = root / "src/mcp_standby_proxy/_version.py"
        init_path = root / "src/mcp_standby_proxy/__init__.py"
        if "version" in project:
            errors.append("pyproject.toml must not duplicate a static project.version")
        if version_path.is_file() and init_path.is_file():
            version_text = version_path.read_text(encoding="utf-8")
            match = re.search(
                r'^VERSION\s*=\s*["\']([^"\']+)["\']',
                version_text,
                re.MULTILINE,
            )
            init_text = init_path.read_text(encoding="utf-8")
            proxy_path = root / "src/mcp_standby_proxy/proxy.py"
            proxy_text = proxy_path.read_text(encoding="utf-8") if proxy_path.is_file() else ""
            if not match:
                errors.append("version source must define VERSION as a string literal")
            else:
                version = match.group(1)
                if not re.fullmatch(r"\d+\.\d+\.\d+", version):
                    errors.append("version source must use a semantic x.y.z version")
                changelog_path = root / "CHANGELOG.md"
                readme_path = root / "README.md"
                changelog_text = (
                    changelog_path.read_text(encoding="utf-8")
                    if changelog_path.is_file()
                    else ""
                )
                readme_text = (
                    readme_path.read_text(encoding="utf-8")
                    if readme_path.is_file()
                    else ""
                )
                if f"## [{version}]" not in changelog_text:
                    errors.append("CHANGELOG.md latest release heading must match the package version")
                if f"mcp-standby-proxy=={version}" not in readme_text:
                    errors.append("README.md release pin must match the package version")
            if "from ._version import VERSION as __version__" not in init_text:
                errors.append("__init__.py must import __version__ from the single version source")
            if "from ._version import VERSION as PROXY_VERSION" not in proxy_text:
                errors.append("proxy.py must import PROXY_VERSION from the single version source")

    example_path = root / "examples" / "mcp-standby.example.json"
    if example_path.is_file():
        try:
            example = json.loads(example_path.read_text(encoding="utf-8"))
            errors.extend(_validate_example_config(example))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"example config is not valid JSON: {exc}")

    checked = 0
    for path, rel in iter_repo_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        checked += 1
        rel_posix = rel.as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            if "\u2014" in line:
                errors.append(f"{rel_posix}:{lineno}: contains em dash")
            if "\u2013" in line:
                errors.append(f"{rel_posix}:{lineno}: contains en dash")
            if EMOJI_RE.search(line):
                errors.append(f"{rel_posix}:{lineno}: contains emoji character")
            lowered = line.lower()
            for term in BANNED_TERMS:
                if term in lowered:
                    errors.append(f"{rel_posix}:{lineno}: contains internal reference")
            for label, pattern in BANNED_PATTERNS:
                if pattern.search(line):
                    errors.append(f"{rel_posix}:{lineno}: matches {label}")
        if path.suffix.lower() == ".md":
            errors.extend(_check_markdown_links(root, rel, text))

    if not errors:
        print(f"hygiene check passed ({checked} files scanned, 0 issues)")
    return errors


def main() -> int:
    errors = check_repo(ROOT)
    if errors:
        for err in errors:
            print(err, file=sys.stderr)
        print(f"hygiene check failed ({len(errors)} issue(s))", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
