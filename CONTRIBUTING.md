# Contributing

Contributions and bug reports are welcome.

## Local setup

Clone the repository and use Python 3.11 or newer. No extra packages are required to run the proxy or its tests.

```bash
python scripts/check_repo.py
PYTHONPATH=src python -m unittest discover -s tests -v
```

To verify packaging, install `build` and build the distributions:

```bash
python -m pip install build
python -m build
```

## Guidelines

- Keep runtime dependencies at zero (Python standard library only).
- Add or update unit tests in `tests/test_proxy.py` for behavioral changes.
- Keep commits and pull requests focused on one change.
- Run `python scripts/check_repo.py` before opening a pull request. It checks required files, dependency rules, example config validity, and repository hygiene.
- Do not submit real credentials, personal filesystem paths, or internal host details in code, tests, examples, or documentation.

## Reporting issues

Open an issue at https://github.com/Damilary/mcp-standby-proxy/issues with your OS, Python version, a minimal config snippet, and steps to reproduce.
