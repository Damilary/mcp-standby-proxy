"""Public repository hygiene and sanitization validator for mcp-standby-proxy."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tomllib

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
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        yield path, rel


def check_repo(root: Path = ROOT) -> list[str]:
    errors: list[str] = []

    for rel_str in REQUIRED_FILES:
        if not (root / rel_str).is_file():
            errors.append(f"missing required file: {rel_str}")

    pyproject_path = root / "pyproject.toml"
    if pyproject_path.is_file():
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        deps = data.get("project", {}).get("dependencies", None)
        if deps != []:
            errors.append(f"pyproject.toml must declare zero runtime dependencies, got {deps!r}")

    example_path = root / "examples" / "mcp-standby.example.json"
    if example_path.is_file():
        example = json.loads(example_path.read_text(encoding="utf-8"))
        if not isinstance(example.get("servers"), dict) or not example["servers"]:
            errors.append("examples/mcp-standby.example.json must define non-empty servers")
        for sid, cfg in example.get("servers", {}).items():
            if not isinstance(cfg, dict) or "command" not in cfg:
                errors.append(f"example server {sid!r} must include a command")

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
