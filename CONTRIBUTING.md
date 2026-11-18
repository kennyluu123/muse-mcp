# Contributing to Muse MCP

Thanks for helping make Muse MCP more reliable. This is a small project;
the rules below keep it that way.

## How to contribute

1. Open an issue first for anything bigger than a typo, so scope can be
   agreed before code is written.
2. Fork, create a branch, and make your change.
3. Follow the test-driven rule: **write the failing test first, watch it
   fail, then write the minimal code to pass it.** A change without a
   test that failed before and passes after is not complete.
4. Run the full check locally before opening a pull request:

   ```bash
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   .venv/bin/python -m pip install pytest pytest-asyncio ruff
   .venv/bin/python -m pytest tests/ -q
   .venv/bin/python -m ruff check src/ tests/
   .venv/bin/python -m ruff format --check src/ tests/
   ```

   CI runs the same commands on every push and pull request.
5. Keep the change in scope. Out-of-scope improvements belong in a new
   issue, not in the same pull request.
6. Never commit secrets: no API keys, no key files, no tailnet IPs,
   no `run/` or `.venv/` contents (both are git-ignored).

## Maintenance expectations

- The maintainer reviews issues and pull requests on a best-effort basis;
  there is no guaranteed response time.
- Bug fixes land on `main` first. Features are released as tagged
  versions (see Release policy in README.md).
- The `mcp` SDK dependency is pinned exactly (`mcp==2.3.0`). A bump
  needs the full test suite green against the new version, plus an
  update to `requirements.txt` and `pyproject.toml` in the same change.

## Reporting security issues

Do **not** open a public issue for a security problem. See `SECURITY.md`.
