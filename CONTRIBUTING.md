# Contributing to `brain-graph-mcp`

Thank you for your interest in contributing to `brain-graph-mcp`!

## Core Design Principles

1. **Zero external runtime dependencies:** `brain-graph-mcp` uses only the Python 3.10+ standard library (`sqlite3` with FTS5, `json`, `fcntl`, `pathlib`, `argparse`, `importlib.resources`, etc.). Pull requests must not add third-party packages to `pyproject.toml` `[project.dependencies]`.
2. **Security first:** All graph queries must remain strictly read-only (`mode=ro`, `PRAGMA query_only = ON`, progress-handler timeout, `pragma_*` TVF rejection). File reads must stay sandboxed to the resolved workspace root, and memory writes must preserve secret-pattern rejection and atomic `0o600` / `flock` writes.
3. **Privacy-clean fixtures and docs:** Never commit real personal workspace paths, credentials, API keys, private repositories, or personal identifiers in tests, fixtures, examples, or documentation. Use fictional examples (`Ada Example`, `atlas-api`, `nova-web`, `field-notes`).

## Local Development Setup

```bash
git clone https://github.com/fnuvanch/knowledge_graph.git
cd knowledge_graph

# Option A: editable install in a virtual environment
python3 -m venv .venv
source .venv/bin/activate
pip install -e .

# Option B: run directly from source with zero install
PYTHONPATH=src python3 -m brain_graph_mcp --help
```

## Running Tests

The test suite uses Python's built-in `unittest` module and runs across Python 3.10–3.13 in CI:

```bash
# Run the full unit test suite
PYTHONPATH=src python3 -B -m unittest discover -s tests -v

# Smoke-test the bundled synthetic demo
PYTHONPATH=src python3 -m brain_graph_mcp demo
```

Please make sure every test passes with no warnings or leftover temporary files before opening a pull request.

## Pull Request Checklist

- [ ] Code targets Python `>= 3.10` with `from __future__ import annotations` and clear type annotations.
- [ ] Zero third-party dependencies added.
- [ ] Unit tests added or updated under `tests/` for new CLI flags, installer targets, MCP tools, or bug fixes.
- [ ] `PYTHONPATH=src python3 -B -m unittest discover -s tests -v` and `brain-graph demo` both pass.
- [ ] Security invariants (read-only SQL, sandboxed `brain_read`, secret guardrail, atomic writes) are preserved and tested.
- [ ] Documentation (`README.md`, `docs/`, `CHANGELOG.md`) is updated if user-facing behavior changes.
- [ ] No personal paths, private workspace files (`brain-graph.json`, `memories.md`, `*.db`, `graphify-out/`), or secrets are included in the diff.

## Reporting Bugs & Proposing Features

Please open an issue at [github.com/fnuvanch/knowledge_graph/issues](https://github.com/fnuvanch/knowledge_graph/issues) with:
- Output of `brain-graph status` (with any private paths redacted)
- Python version (`python3 --version`) and OS
- Minimal steps to reproduce (or a synthetic fixture if graph-related)
