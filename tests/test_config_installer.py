"""Tests for brain_graph_mcp.config, brain_graph_mcp.installer, init, and status."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from brain_graph_mcp.builder import build_db
from brain_graph_mcp.cli import check_fts5_available, collect_status, main as cli_main
from brain_graph_mcp.config import (
    BRAIN_GRAPH_CONFIG_SCHEMA,
    detect_obsidian_vault,
    init_workspace,
    resolve_config,
)
from brain_graph_mcp.installer import (
    VALID_CLIENTS,
    get_client_config_path,
    install_client,
)
from brain_graph_mcp.memory import MemoryStore
from tests.fixture_workspace import create_temp_workspace


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
        rc = cli_main(argv)
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


class TestConfigPrecedenceAndOwnerFacts(unittest.TestCase):
    """Verify config precedence, Obsidian auto-detection, and owner vs no-owner facts."""

    def test_auto_detects_obsidian_vault_when_present(self) -> None:
        ws = create_temp_workspace(write_config=False, with_obsidian_vault=True)
        try:
            detected = detect_obsidian_vault(ws.root)
            self.assertEqual(detected, ws.vault_dir)
            cfg = resolve_config(workspace=ws.root, env={})
            self.assertTrue(cfg.obsidian_auto_detected)
            self.assertEqual(cfg.memories_md, ws.vault_dir / "memories.md")
        finally:
            ws.cleanup()

    def test_falls_back_to_workspace_memories_without_obsidian(self) -> None:
        ws = create_temp_workspace(write_config=False, with_obsidian_vault=False)
        try:
            self.assertIsNone(detect_obsidian_vault(ws.root))
            cfg = resolve_config(workspace=ws.root, env={})
            self.assertFalse(cfg.obsidian_auto_detected)
            self.assertEqual(cfg.memories_md, ws.root / "memories.md")
        finally:
            ws.cleanup()

    def test_precedence_cli_over_env_over_json(self) -> None:
        ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        try:
            custom_db_env = ws.root / "env_override.db"
            custom_db_cli = ws.root / "cli_override.db"
            env = {"BRAIN_GRAPH_DB": str(custom_db_env)}

            # Env overrides workspace default
            cfg_env = resolve_config(workspace=ws.root, env=env)
            self.assertEqual(cfg_env.db_path, custom_db_env.resolve())

            # CLI overrides env
            cfg_cli = resolve_config(workspace=ws.root, db_path=custom_db_cli, env=env)
            self.assertEqual(cfg_cli.db_path, custom_db_cli.resolve())
        finally:
            ws.cleanup()

    def test_owner_vs_no_owner_fact_extraction(self) -> None:
        ws_owner = create_temp_workspace(write_config=True, owner_name="Ada Example")
        ws_no_owner = create_temp_workspace(write_config=True, owner_name=None)
        try:
            cfg_owner = resolve_config(workspace=ws_owner.root, env={})
            build_db(cfg_owner)
            with sqlite3.connect(f"file:{ws_owner.db_path.as_posix()}?mode=ro", uri=True) as conn:
                owner_career = conn.execute(
                    "SELECT COUNT(*) FROM profile_facts WHERE category IN ('identity', 'career')"
                ).fetchone()[0]
            self.assertGreater(owner_career, 0)

            cfg_none = resolve_config(workspace=ws_no_owner.root, env={})
            build_db(cfg_none)
            with sqlite3.connect(f"file:{ws_no_owner.db_path.as_posix()}?mode=ro", uri=True) as conn:
                no_owner_career = conn.execute(
                    "SELECT COUNT(*) FROM profile_facts WHERE category IN ('identity', 'career')"
                ).fetchone()[0]
                generic_facts = conn.execute("SELECT COUNT(*) FROM profile_facts").fetchone()[0]
            self.assertEqual(no_owner_career, 0)
            self.assertGreater(generic_facts, 0)
        finally:
            ws_owner.cleanup()
            ws_no_owner.cleanup()


class TestClientInstaller(unittest.TestCase):
    """Verify installer dry-run, merge, and backup against an isolated temp HOME."""

    def test_dry_run_and_merge_with_backup_for_all_clients(self) -> None:
        ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        try:
            for client in VALID_CLIENTS:
                with self.subTest(client=client), tempfile.TemporaryDirectory(prefix="bg_home_") as tmp_home:
                    home = Path(tmp_home)
                    cfg_path = get_client_config_path(client, home=home)
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    cfg_path.write_text(
                        json.dumps({"mcpServers": {"existing-server": {"command": "echo"}}}, indent=2),
                        encoding="utf-8",
                    )

                    # Dry run must not modify existing config or create backup
                    dry = install_client(client, workspace=ws.root, dry_run=True, home=home)
                    self.assertTrue(dry["dry_run"])
                    self.assertNotIn("brain-graph", json.loads(cfg_path.read_text(encoding="utf-8"))["mcpServers"])

                    # Real install merges without clobbering existing-server and writes backup
                    res = install_client(client, workspace=ws.root, dry_run=False, home=home)
                    self.assertFalse(res["dry_run"])
                    self.assertTrue(res["backup_path"])
                    self.assertTrue(Path(res["backup_path"]).exists())

                    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertIn("existing-server", updated["mcpServers"])
                    self.assertIn("brain-graph", updated["mcpServers"])
        finally:
            ws.cleanup()

    def test_valid_clients_includes_claude_desktop(self) -> None:
        self.assertEqual(
            VALID_CLIENTS,
            ("antigravity", "claude", "claude-desktop", "cursor"),
        )

    def test_claude_desktop_paths_macos_linux_and_windows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_home_") as tmp_home:
            home = Path(tmp_home).resolve()
            mac_path = get_client_config_path("claude-desktop", home=home, platform="darwin")
            self.assertEqual(
                mac_path,
                home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json",
            )

            linux_path = get_client_config_path("claude-desktop", home=home, platform="linux")
            self.assertEqual(
                linux_path,
                home / ".config" / "Claude" / "claude_desktop_config.json",
            )

            win_appdata = home / "CustomAppData"
            win_path = get_client_config_path(
                "claude-desktop",
                home=home,
                platform="win32",
                env={"APPDATA": str(win_appdata)},
            )
            self.assertEqual(
                win_path,
                win_appdata / "Claude" / "claude_desktop_config.json",
            )

            win_fallback = get_client_config_path(
                "claude-desktop",
                home=home,
                platform="win32",
                env={},
            )
            self.assertEqual(
                win_fallback,
                home / "AppData" / "Roaming" / "Claude" / "claude_desktop_config.json",
            )

    def test_claude_desktop_merge_backup_and_dry_run_macos_and_linux(self) -> None:
        ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        try:
            for plat in ("darwin", "linux"):
                with self.subTest(platform=plat), tempfile.TemporaryDirectory(prefix="bg_home_") as tmp_home:
                    home = Path(tmp_home).resolve()
                    cfg_path = get_client_config_path("claude-desktop", home=home, platform=plat)
                    cfg_path.parent.mkdir(parents=True, exist_ok=True)
                    original = {
                        "globalShortcut": "Cmd+Space",
                        "mcpServers": {"other-tool": {"command": "node", "args": ["server.js"]}},
                    }
                    cfg_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

                    dry = install_client(
                        "claude-desktop",
                        workspace=ws.root,
                        dry_run=True,
                        home=home,
                        platform=plat,
                    )
                    self.assertTrue(dry["dry_run"])
                    self.assertIsNone(dry["backup_path"])
                    self.assertEqual(dry["config_path"], str(cfg_path))
                    self.assertIn("brain-graph", dry["merged"]["mcpServers"])
                    self.assertIn("other-tool", dry["merged"]["mcpServers"])
                    # On-disk file remains unmodified after dry-run
                    self.assertNotIn(
                        "brain-graph",
                        json.loads(cfg_path.read_text(encoding="utf-8"))["mcpServers"],
                    )

                    res = install_client(
                        "claude-desktop",
                        workspace=ws.root,
                        dry_run=False,
                        home=home,
                        platform=plat,
                    )
                    self.assertFalse(res["dry_run"])
                    self.assertIsNotNone(res["backup_path"])
                    backup_p = Path(res["backup_path"])
                    self.assertTrue(backup_p.exists())
                    self.assertIn(".bak-", backup_p.name)

                    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(updated["globalShortcut"], "Cmd+Space")
                    self.assertIn("other-tool", updated["mcpServers"])
                    self.assertIn("brain-graph", updated["mcpServers"])
                    self.assertEqual(
                        updated["mcpServers"]["brain-graph"]["args"][-1],
                        str(ws.root),
                    )
        finally:
            ws.cleanup()

    def test_cli_install_claude_desktop_dry_run(self) -> None:
        ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        try:
            with tempfile.TemporaryDirectory(prefix="bg_home_") as tmp_home:
                with mock.patch.dict(os.environ, {"HOME": tmp_home}):
                    rc, out, err = _run_cli(
                        ["install", "--client", "claude-desktop", "--workspace", str(ws.root), "--dry-run"]
                    )
            self.assertEqual(rc, 0, msg=err)
            payload = json.loads(out)
            self.assertIn("brain-graph", payload["mcpServers"])
            self.assertEqual(payload["mcpServers"]["brain-graph"]["args"][-1], str(ws.root))
        finally:
            ws.cleanup()


class TestBrainGraphInit(unittest.TestCase):
    """Verify `brain-graph init` across fresh, vault, owner, and overwrite scenarios."""

    def test_init_fresh_workspace_prints_next_steps_and_valid_schema(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_init_fresh_") as tmpdir:
            ws_root = Path(tmpdir).resolve()
            rc, out, err = _run_cli(["init", "--workspace", str(ws_root)])
            self.assertEqual(rc, 0, msg=err)

            cfg_path = ws_root / "brain-graph.json"
            self.assertTrue(cfg_path.is_file())
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8"))

            allowed_keys = set(BRAIN_GRAPH_CONFIG_SCHEMA["properties"].keys())
            self.assertEqual(set(cfg_data.keys()), allowed_keys)
            self.assertEqual(cfg_data["owner"]["name"], "")
            self.assertIsNone(cfg_data["obsidian_vault"])

            self.assertIn("graphify .", out)
            self.assertIn(f"brain-graph build --workspace {ws_root}", out)
            self.assertIn("claude-desktop", out)
            self.assertIn(f"--workspace {ws_root}", out)

    def test_init_auto_detects_obsidian_vault_and_sets_owner(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_init_vault_") as tmpdir:
            ws_root = Path(tmpdir).resolve()
            vault_dir = ws_root / "field-notes"
            (vault_dir / ".obsidian").mkdir(parents=True, exist_ok=True)

            rc, out, err = _run_cli(
                ["init", "--workspace", str(ws_root), "--owner", "Ada Example"]
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("(auto-detected)", out)
            self.assertIn("Ada Example", out)

            cfg_data = json.loads((ws_root / "brain-graph.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_data["owner"]["name"], "Ada Example")
            self.assertEqual(cfg_data["obsidian_vault"], "field-notes")

            resolved = resolve_config(workspace=ws_root, env={})
            self.assertEqual(resolved.owner.name, "Ada Example")
            self.assertEqual(resolved.obsidian_vault, vault_dir)
            self.assertEqual(resolved.memories_md, vault_dir / "memories.md")

    def test_init_explicit_vault_overrides_autodetect(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_init_explicit_vault_") as tmpdir:
            ws_root = Path(tmpdir).resolve()
            (ws_root / "auto-vault" / ".obsidian").mkdir(parents=True, exist_ok=True)
            custom_vault = ws_root / "custom-notes"
            custom_vault.mkdir(parents=True, exist_ok=True)

            rc, out, err = _run_cli(
                ["init", "--workspace", str(ws_root), "--vault", "custom-notes"]
            )
            self.assertEqual(rc, 0, msg=err)
            self.assertNotIn("(auto-detected)", out)

            cfg_data = json.loads((ws_root / "brain-graph.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg_data["obsidian_vault"], "custom-notes")

    def test_init_refuses_overwrite_without_force_and_allows_force(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_init_force_") as tmpdir:
            ws_root = Path(tmpdir).resolve()
            rc1, _, err1 = _run_cli(["init", "--workspace", str(ws_root), "--owner", "First Owner"])
            self.assertEqual(rc1, 0, msg=err1)

            # Second init without --force must fail and preserve existing file
            rc2, _, err2 = _run_cli(["init", "--workspace", str(ws_root), "--owner", "Second Owner"])
            self.assertEqual(rc2, 1)
            self.assertIn("--force", err2)
            preserved = json.loads((ws_root / "brain-graph.json").read_text(encoding="utf-8"))
            self.assertEqual(preserved["owner"]["name"], "First Owner")

            # With --force it overwrites cleanly
            rc3, out3, err3 = _run_cli(
                ["init", "--workspace", str(ws_root), "--owner", "Ada Example", "--force"]
            )
            self.assertEqual(rc3, 0, msg=err3)
            self.assertIn("Overwrote", out3)
            overwritten = json.loads((ws_root / "brain-graph.json").read_text(encoding="utf-8"))
            self.assertEqual(overwritten["owner"]["name"], "Ada Example")

    def test_init_notes_existing_graph_json_and_errors_on_missing_dir(self) -> None:
        ws = create_temp_workspace(write_config=False, with_obsidian_vault=True)
        try:
            rc, out, err = _run_cli(["init", "--workspace", str(ws.root)])
            self.assertEqual(rc, 0, msg=err)
            self.assertIn("detected", out.lower())
            self.assertIn(f"brain-graph build --workspace {ws.root}", out)
        finally:
            ws.cleanup()

        with self.assertRaises(FileNotFoundError):
            init_workspace(Path("/nonexistent/brain-graph-workspace-does-not-exist"))


class TestEnhancedStatusDiagnostics(unittest.TestCase):
    """Verify enhanced `brain-graph status` diagnostics and `--check` doctor mode."""

    def test_status_unbuilt_workspace_is_readonly_and_fails_check(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_status_empty_") as tmpdir:
            ws_root = Path(tmpdir).resolve()
            (ws_root / "vault" / ".obsidian").mkdir(parents=True, exist_ok=True)

            rc, out, err = _run_cli(["status", "--workspace", str(ws_root), "--format", "json"])
            self.assertEqual(rc, 0, msg=err)
            data = json.loads(out)

            self.assertTrue(check_fts5_available())
            self.assertTrue(data["runtime"]["python_ok"])
            self.assertTrue(data["runtime"]["fts5_available"])
            self.assertTrue(data["runtime"]["sqlite_version"])
            self.assertIsNone(data["config_path"])
            self.assertFalse(data["graph_exists"])
            self.assertFalse(data["db_exists"])
            self.assertEqual(data["obsidian_vault"], str(ws_root / "vault"))
            self.assertTrue(data["obsidian_auto_detected"])
            self.assertFalse(data["memories_md_exists"])
            self.assertFalse(data["ready"])

            # Status must stay read-only and never create memories files as a side effect
            self.assertFalse((ws_root / "vault" / "memories.md").exists())
            self.assertFalse((ws_root / "graphify-out" / "brain_memories.db").exists())

            # --check fails on unbuilt workspace
            rc_chk, out_md, err_chk = _run_cli(["status", "--workspace", str(ws_root), "--check"])
            self.assertEqual(rc_chk, 1, msg=err_chk)
            self.assertIn("Python:", out_md)
            self.assertIn("SQLite:", out_md)
            self.assertIn("FTS5: available", out_md)
            self.assertIn("needs attention", out_md)

    def test_status_healthy_stale_and_with_memories(self) -> None:
        ws = create_temp_workspace(write_config=True, owner_name="Ada Example", with_obsidian_vault=True)
        try:
            cfg = resolve_config(workspace=ws.root, env={})
            build_db(cfg)

            rc_ok, out_json, err_ok = _run_cli(
                ["status", "--workspace", str(ws.root), "--format", "json", "--check"]
            )
            self.assertEqual(rc_ok, 0, msg=err_ok)
            data = json.loads(out_json)
            self.assertTrue(data["ready"])
            self.assertTrue(data["runtime"]["python_ok"])
            self.assertTrue(data["runtime"]["fts5_available"])
            self.assertEqual(data["config_path"], str(ws.config_json))
            self.assertTrue(data["graph_exists"])
            self.assertTrue(data["db_exists"])
            self.assertFalse(data["staleness"]["stale"])
            self.assertEqual(data["obsidian_vault"], str(ws.vault_dir))
            self.assertFalse(data["memories_md_exists"])

            # Add a memory and confirm status reflects it
            store = MemoryStore(md_path=cfg.memories_md, db_path=cfg.memories_db, config=cfg)
            store.remember("Use SQLite FTS5 for local search.", category="decision", project="atlas-api")
            info_mem = collect_status(workspace=ws.root)
            self.assertTrue(info_mem["memories_md_exists"])
            self.assertEqual(info_mem["memory_stats"]["total"], 1)

            # Modify graph.json so DB becomes genuinely stale
            graph_doc = json.loads(ws.graph_json.read_text(encoding="utf-8"))
            graph_doc["nodes"].append(
                {
                    "id": "stale_probe_node",
                    "label": "Stale Probe",
                    "file_type": "concept",
                    "source_file": "README.md",
                }
            )
            ws.graph_json.write_text(json.dumps(graph_doc), encoding="utf-8")
            rc_stale, out_stale, _ = _run_cli(
                ["status", "--workspace", str(ws.root), "--format", "json", "--check"]
            )
            self.assertEqual(rc_stale, 1)
            stale_data = json.loads(out_stale)
            self.assertTrue(stale_data["staleness"]["stale"])
            self.assertFalse(stale_data["ready"])
        finally:
            ws.cleanup()


if __name__ == "__main__":
    unittest.main()
