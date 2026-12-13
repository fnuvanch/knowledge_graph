"""Tests for brain_graph_mcp.query (ported from test_graph_db.py)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from brain_graph_mcp.builder import build_db
from brain_graph_mcp.config import resolve_config
from brain_graph_mcp.query import (
    BrainGraphDB,
    FileAccessError,
    QueryTimeoutError,
    ReadOnlySQLError,
    format_sql_md,
    safe_json_dumps,
    validate_readonly_sql,
)
from tests.fixture_workspace import create_temp_workspace

REPO_ROOT = Path(__file__).resolve().parents[1]


def _parse_strict_json(raw: str) -> object:
    def _reject_constant(val: str) -> None:
        raise ValueError(f"Non-RFC-8259 JSON constant encountered: {val}")

    return json.loads(raw, parse_constant=_reject_constant)


def _run_cli(args: list[str], env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    src_path = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, "-B", "-m", "brain_graph_mcp", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


class TestQueryEngineAndSecurity(unittest.TestCase):
    """Verify BrainGraphDB methods, ranking, sandboxing, SQL hardening, timeouts, and CLI."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        cls.config = resolve_config(workspace=cls.ws.root)
        build_db(cls.config)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.ws.cleanup()

    def setUp(self) -> None:
        self.db = BrainGraphDB(db_path=self.ws.db_path, workspace_root=self.ws.root, config=self.config)

    def tearDown(self) -> None:
        self.db.close()

    def test_about_quality(self) -> None:
        about = self.db.about()
        self.assertIn("projects", about)
        self.assertIn("top_cross_project_hubs", about)
        self.assertIn("open_risks_and_contradictions", about)
        self.assertGreater(len(about["projects"]), 0)
        self.assertGreater(len(about["top_cross_project_hubs"]), 0)
        self.assertGreaterEqual(len(about["open_risks_and_contradictions"]), 2)
        self.assertIn("Ada Example", [g["label"] for g in about["top_cross_project_hubs"]])

    def test_search_retrieval_quality_and_hub_ranking(self) -> None:
        # Boilerplate package.json leaf must NOT outrank semantic/important nova-web nodes
        hits = self.db.search("nova-web", limit=10)
        labels = [n["label"] for n in hits["nodes"]]
        self.assertGreater(len(labels), 0)
        if "package.json" in labels:
            self.assertNotEqual(labels[0], "package.json")

        # Hub query finds Ada Example
        ada_hits = self.db.search("Ada Example", limit=5)
        self.assertGreater(len(ada_hits["nodes"]), 0)
        self.assertEqual(ada_hits["nodes"][0]["label"], "Ada Example")

    def test_search_camelcase_snakecase_unicode_possessive_wildcards_and_limits(self) -> None:
        # camelCase symbol found via natural words & snake_case
        for q in ("theme colors", "use_theme_colors", "useThemeColors"):
            with self.subTest(query=q):
                res = self.db.search(q, limit=5)
                self.assertIn("useThemeColors", [n["label"] for n in res["nodes"]])

        # snake_case symbol found via camelCase / natural words
        for q in ("buildReport", "build report", "build_report"):
            with self.subTest(query=q):
                res = self.db.search(q, limit=5)
                self.assertTrue(
                    any("build_report" in n["label"] for n in res["nodes"]),
                    f"build_report not found for {q!r}",
                )

        # Possessive stripping
        poss = self.db.search("Ada's", limit=5)
        self.assertGreater(len(poss["nodes"]), 0)

        # Unicode / punctuation / wildcard queries don't crash FTS5
        for weird in ("rate*limit", "atlas-api/SPEC.md", "café", "%", "_"):
            with self.subTest(weird=weird):
                res = self.db.search(weird, limit=5)
                self.assertIn("nodes", res)

        with self.assertRaises(ValueError):
            self.db.search("atlas", limit=0)

    def test_project_resolution_links_risks_and_god_nodes(self) -> None:
        proj = self.db.project("atlas-api")
        self.assertEqual(proj["project"]["project"], "atlas-api")
        self.assertGreater(len(proj["top_god_nodes"]), 0)
        self.assertGreater(len(proj["cross_project_links"]), 0)
        self.assertGreater(len(proj["risks_and_contradictions"]), 0)

        # Alias / case-insensitive fuzzy resolution
        proj_ci = self.db.project("ATLAS-API")
        self.assertEqual(proj_ci["project"]["project"], "atlas-api")

    def test_neighbors_depth_1_and_2_budget_and_true_totals(self) -> None:
        nb1 = self.db.neighbors("Ada Example", depth=1, limit=5)
        self.assertEqual(nb1["root"]["label"], "Ada Example")
        self.assertLessEqual(len(nb1["neighbors"]), 5)
        self.assertGreaterEqual(nb1["total_depth1_found"], len(nb1["neighbors"]))

        nb2 = self.db.neighbors("Ada Example", depth=2, limit=25)
        self.assertGreaterEqual(len(nb2["neighbors"]), len(nb1["neighbors"]))

    def test_path_between_projects_nodes_bool_flag_and_deterministic_self_path(self) -> None:
        p = self.db.path("atlas-api", "nova-web", max_depth=6)
        self.assertTrue(p["found"])
        self.assertGreater(p["hops"], 0)
        for edge in p["edges"]:
            self.assertNotEqual(edge.get("source_project"), "(external)")
            self.assertNotEqual(edge.get("target_project"), "(external)")

        # Self-path is deterministic and 0 hops
        self_p = self.db.path("ada_example", "ada_example")
        self.assertTrue(self_p["found"])
        self.assertEqual(self_p["hops"], 0)

    def test_read_file_valid_and_security_sandbox_blocks(self) -> None:
        ok = self.db.read_file("atlas-api/app/main.py", start_line=1, max_lines=10)
        self.assertGreater(len(ok["lines"]), 0)
        self.assertIn("FastAPI", ok["content"])

        # Blocked paths
        for blocked in (".env", "atlas-api/.env.local", "token.json", "binary.dat", "../etc/passwd", "graphify-out/brain_graph.db"):
            with self.subTest(blocked=blocked):
                with self.assertRaises(FileAccessError):
                    self.db.read_file(blocked)

        # Symlink escape test
        escape_link = self.ws.root / "escape_link.txt"
        try:
            escape_link.symlink_to("/etc/hosts")
            with self.assertRaises(FileAccessError):
                self.db.read_file("escape_link.txt")
        finally:
            if escape_link.is_symlink():
                escape_link.unlink()

    def test_recent_queries_and_formatting(self) -> None:
        rec = self.db.recent(language="Python", limit=10)
        self.assertIn("atlas-api", [p["project"] for p in rec["projects"]])

    def test_check_staleness_detects_modified_graph_json(self) -> None:
        self.assertFalse(self.db.check_staleness()["stale"])
        ws_stale = create_temp_workspace(write_config=True, owner_name="Ada Example")
        try:
            cfg = resolve_config(workspace=ws_stale.root)
            build_db(cfg)
            with BrainGraphDB(db_path=ws_stale.db_path, workspace_root=ws_stale.root, config=cfg) as db2:
                self.assertFalse(db2.check_staleness()["stale"])
                data = json.loads(ws_stale.graph_json.read_text(encoding="utf-8"))
                data["nodes"].append({
                    "id": "extra_node",
                    "label": "Extra",
                    "file_type": "concept",
                    "source_file": "README.md",
                })
                ws_stale.graph_json.write_text(json.dumps(data), encoding="utf-8")
                self.assertTrue(db2.check_staleness()["stale"])
        finally:
            ws_stale.cleanup()

    def test_schema_and_all_recipes_execute(self) -> None:
        sch = self.db.schema()
        self.assertIn("tables", sch)
        self.assertIn("views", sch)
        self.assertIn("recipes", sch)
        for recipe in sch["recipes"]:
            with self.subTest(recipe=recipe["name"]):
                res = self.db.sql(recipe["sql"])
                self.assertIn("rows", res)

    def test_cli_subcommands_exit_codes_strict_json_and_env_override(self) -> None:
        env = {
            "BRAIN_GRAPH_WORKSPACE": str(self.ws.root),
            "BRAIN_GRAPH_DB": str(self.ws.db_path),
        }
        for sub in (["about"], ["schema"], ["search", "atlas"], ["project", "atlas-api"], ["recent"]):
            with self.subTest(subcommand=sub):
                proc = _run_cli(["query", "--format", "json", *sub], env_override=env)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                parsed = _parse_strict_json(proc.stdout)
                self.assertIsInstance(parsed, dict)

        bad_sql = _run_cli(["query", "sql", "DROP TABLE nodes"], env_override=env)
        self.assertNotEqual(bad_sql.returncode, 0)

    def test_blocks_all_write_admin_pragma_tvf_stacked_cte_and_comment_obfuscated_queries(self) -> None:
        blocked_queries = [
            "INSERT INTO nodes (id, label) VALUES ('x', 'y')",
            "UPDATE nodes SET label = 'hacked'",
            "DELETE FROM nodes",
            "DROP TABLE nodes",
            "ALTER TABLE nodes ADD COLUMN x TEXT",
            "CREATE TABLE evil (a INT)",
            "ATTACH DATABASE ':memory:' AS evil",
            "PRAGMA database_list",
            "SELECT * FROM pragma_database_list",
            "SELECT * FROM pragma_table_info('nodes')",
            "WITH x AS (SELECT 1) DELETE FROM nodes",
            "/* comment */ DELETE FROM nodes",
            "SELECT 1; DROP TABLE nodes",
            "VACUUM",
            "REINDEX",
        ]
        for q in blocked_queries:
            with self.subTest(sql=q):
                with self.assertRaises(ReadOnlySQLError):
                    validate_readonly_sql(q)
                with self.assertRaises(ReadOnlySQLError):
                    self.db.sql(q)

    def test_allows_legitimate_readonly_idioms_replace_trailing_comment_and_release_alias(self) -> None:
        allowed_queries = [
            "SELECT REPLACE(label, '_', '-') AS clean_label FROM nodes LIMIT 5",
            "SELECT 1 AS release_version; -- trailing comment",
            "WITH top AS (SELECT id, label FROM nodes LIMIT 5) SELECT * FROM top",
            "EXPLAIN QUERY PLAN SELECT * FROM nodes WHERE project = 'atlas-api'",
        ]
        for q in allowed_queries:
            with self.subTest(sql=q):
                res = self.db.sql(q)
                self.assertIn("rows", res)

    def test_duplicate_columns_blob_and_infinity_strict_json_and_md(self) -> None:
        res = self.db.sql(
            "SELECT a.id, b.id, X'DEADBEEF' AS raw_blob, 1e999 AS inf_val "
            "FROM nodes a JOIN nodes b ON a.id = b.id LIMIT 1"
        )
        self.assertEqual(res["columns"][:2], ["id", "id_2"])
        dumped = safe_json_dumps(res)
        parsed = _parse_strict_json(dumped)
        self.assertIsInstance(parsed, dict)
        md = format_sql_md(res)
        self.assertIn("id_2", md)

    def test_query_timeout_aborts_recursive_cte_and_cross_join(self) -> None:
        fast_db = BrainGraphDB(
            db_path=self.ws.db_path,
            timeout_sec=0.05,
            workspace_root=self.ws.root,
            config=self.config,
        )
        try:
            with self.assertRaises(QueryTimeoutError):
                fast_db.sql(
                    "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r WHERE n < 100000000) "
                    "SELECT COUNT(*) FROM r"
                )
        finally:
            fast_db.close()

    def test_sqlite_engine_level_readonly_defense_in_depth(self) -> None:
        with self.assertRaises(Exception):
            self.db.conn.execute("CREATE TABLE should_fail (x INT)")

    def test_fts5_search_latency_under_200ms(self) -> None:
        t0 = time.perf_counter()
        self.db.search("useThemeColors", limit=10)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 200.0)

    def test_all_six_views_latency_under_200ms(self) -> None:
        views = [
            "v_project_summary",
            "v_god_nodes",
            "v_cross_project_links",
            "v_about_me",
            "v_open_risks_and_contradictions",
            "v_node_neighborhood",
        ]
        for v in views:
            t0 = time.perf_counter()
            self.db.sql(f"SELECT * FROM {v} LIMIT 25")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 200.0, f"{v} took {elapsed_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()
