"""Module entrypoint for ``python -m brain_graph_mcp``."""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
