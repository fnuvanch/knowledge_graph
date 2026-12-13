"""Reusable temporary workspace fixture for brain-graph-mcp tests."""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

FIXTURE_GRAPH_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "brain_graph_mcp"
    / "fixtures"
    / "demo_graph.json"
)


@dataclass
class TempWorkspace:
    root: Path
    graphify_dir: Path
    graph_json: Path
    manifest_json: Path
    db_path: Path
    vault_dir: Path
    memories_md: Path
    memories_db: Path
    config_json: Path
    _tmpdir: tempfile.TemporaryDirectory[str]

    def cleanup(self) -> None:
        self._tmpdir.cleanup()


def create_temp_workspace(
    *,
    write_config: bool = True,
    owner_name: str | None = "Ada Example",
    with_obsidian_vault: bool = True,
) -> TempWorkspace:
    """Create an isolated temp workspace populated with demo_graph.json and sample files."""
    tmpdir = tempfile.TemporaryDirectory(prefix="brain_graph_test_")
    root = Path(tmpdir.name).resolve()

    graphify_dir = root / "graphify-out"
    graphify_dir.mkdir(parents=True, exist_ok=True)
    graph_json = graphify_dir / "graph.json"
    shutil.copyfile(FIXTURE_GRAPH_PATH, graph_json)

    # Create sample workspace files for brain_read & manifest
    now = time.time()
    sample_files: dict[str, str] = {
        "README.md": "# Demo Workspace\n\nContains atlas-api, nova-web, and field-notes.\n",
        "ARCHITECTURE.md": "# Architecture\n\nShared event contracts.\n",
        "atlas-api/README.md": "# Atlas API\n\nPython FastAPI backend.\n",
        "atlas-api/SPEC.md": "# Rate Limit Spec\n\nSliding-window 100 req/min.\n",
        "atlas-api/app/main.py": "from fastapi import FastAPI\n\ndef createApp():\n    return FastAPI()\n",
        "atlas-api/app/services/reporting.py": "def build_report():\n    return {'status': 'ok'}\n",
        "atlas-api/app/middleware/rate_limit.py": "class FixedWindowRateLimiter:\n    limit = 60\n",
        "nova-web/README.md": "# Nova Web\n\nTypeScript React dashboard.\n",
        "nova-web/package.json": '{\n  "name": "nova-web",\n  "version": "0.1.0"\n}\n',
        "nova-web/src/hooks/useThemeColors.ts": "export function useThemeColors() {\n  return { bg: '#ffffff', fg: '#111111' };\n}\n",
        "field-notes/Home.md": "# Field Notes\n\nWelcome to Ada Example's vault.\n",
        "field-notes/Profile.md": "# Ada Example\n\nStaff Systems Engineer at Meridian Labs.\n",
        ".env": "OPENAI_API_KEY=sk-test-secret-do-not-read\n",
        "atlas-api/.env.local": "DATABASE_URL=postgres://user:pass@localhost/db\n",
        "token.json": '{"access_token": "secret"}\n',
    }
    manifest: dict[str, float] = {}
    for rel, content in sample_files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        manifest[rel] = now

    # Binary file with NUL bytes (must be blocked by brain_read)
    (root / "binary.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    manifest_json = graphify_dir / "manifest.json"
    manifest_json.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    vault_dir = root / "vault"
    if with_obsidian_vault:
        (vault_dir / ".obsidian").mkdir(parents=True, exist_ok=True)
        (vault_dir / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    else:
        vault_dir.mkdir(parents=True, exist_ok=True)

    memories_md = vault_dir / "memories.md"
    memories_db = graphify_dir / "brain_memories.db"
    db_path = graphify_dir / "brain_graph.db"
    config_json = root / "brain-graph.json"

    if write_config:
        cfg: dict[str, object] = {
            "obsidian_vault": "vault" if with_obsidian_vault else None,
            "project_status": {
                "atlas-api": "active",
                "nova-web": "active",
                "field-notes": "active",
            },
        }
        if owner_name is not None:
            cfg["owner"] = {
                "name": owner_name,
                "aliases": [],
                "node_ids": ["ada_example"],
            }
        config_json.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    return TempWorkspace(
        root=root,
        graphify_dir=graphify_dir,
        graph_json=graph_json,
        manifest_json=manifest_json,
        db_path=db_path,
        vault_dir=vault_dir,
        memories_md=memories_md,
        memories_db=memories_db,
        config_json=config_json,
        _tmpdir=tmpdir,
    )
