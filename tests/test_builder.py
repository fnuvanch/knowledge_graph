"""Tests for brain_graph_mcp.builder (ported from test_graph_db.py)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import unittest
from pathlib import Path

from brain_graph_mcp.builder import build_db
from brain_graph_mcp.config import resolve_config
from tests.fixture_workspace import create_temp_workspace


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


class TestBuilderParityAndIntegrity(unittest.TestCase):
    """Verify build_db matches demo_graph.json and satisfies SQLite & view invariants."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        cls.config = resolve_config(workspace=cls.ws.root)
        cls.stats = build_db(cls.config)
        cls.graph_bytes = cls.ws.graph_json.read_bytes()
        cls.graph_sha256 = hashlib.sha256(cls.graph_bytes).hexdigest()
        cls.graph = json.loads(cls.graph_bytes.decode("utf-8"))
        cls.conn = _open_ro(cls.ws.db_path)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.conn.close()
        cls.ws.cleanup()

    def test_sqlite_pragmas_integrity_foreign_keys_and_permissions(self) -> None:
        fk_errors = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        self.assertEqual(fk_errors, [], f"Foreign key violations found: {fk_errors[:5]}")

        integrity = [tuple(r) for r in self.conn.execute("PRAGMA integrity_check").fetchall()]
        self.assertEqual(integrity, [("ok",)])

        mode = stat.S_IMODE(self.ws.db_path.stat().st_mode)
        self.assertEqual(mode, 0o600, f"Expected mode 0o600, got {oct(mode)}")

    def test_exact_counts_parity_with_graph_json(self) -> None:
        expected_nodes = len(self.graph["nodes"])
        expected_edges = len(self.graph["links"])
        expected_hyperedges = len(self.graph["hyperedges"])
        expected_communities = len({n["community"] for n in self.graph["nodes"] if "community" in n})

        db_nodes = self.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        db_edges = self.conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        db_hyperedges = self.conn.execute("SELECT COUNT(*) FROM hyperedges").fetchone()[0]
        db_communities = self.conn.execute("SELECT COUNT(*) FROM communities").fetchone()[0]
        db_nodes_fts = self.conn.execute("SELECT COUNT(*) FROM nodes_fts").fetchone()[0]
        db_facts = self.conn.execute("SELECT COUNT(*) FROM profile_facts").fetchone()[0]
        db_facts_fts = self.conn.execute("SELECT COUNT(*) FROM facts_fts").fetchone()[0]

        self.assertEqual(db_nodes, expected_nodes)
        self.assertEqual(db_edges, expected_edges)
        self.assertEqual(db_hyperedges, expected_hyperedges)
        self.assertEqual(db_communities, expected_communities)
        self.assertEqual(db_nodes_fts, expected_nodes)
        self.assertGreater(db_facts, 0)
        self.assertEqual(db_facts_fts, db_facts)

    def test_projects_table_covers_workspace_dirs_plus_root_and_external(self) -> None:
        expected_projects = {"atlas-api", "nova-web", "field-notes", "vault", "(root)", "(external)"}
        db_projects = {r[0] for r in self.conn.execute("SELECT project FROM projects").fetchall()}
        self.assertEqual(db_projects, expected_projects)

        sum_nodes = self.conn.execute("SELECT SUM(node_count) FROM projects").fetchone()[0]
        total_nodes = self.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        self.assertEqual(sum_nodes, total_nodes)

        mismatched = self.conn.execute(
            "SELECT project FROM projects WHERE ast_nodes + semantic_nodes != node_count"
        ).fetchall()
        self.assertEqual(mismatched, [])

    def test_profile_facts_grounding_and_risk_extraction(self) -> None:
        null_source = self.conn.execute(
            "SELECT COUNT(*) FROM profile_facts WHERE source_file IS NULL OR TRIM(source_file) = ''"
        ).fetchone()[0]
        null_node = self.conn.execute(
            "SELECT COUNT(*) FROM profile_facts WHERE node_id IS NULL OR TRIM(node_id) = ''"
        ).fetchone()[0]
        orphan_nodes = self.conn.execute(
            "SELECT COUNT(*) FROM profile_facts pf LEFT JOIN nodes n ON n.id = pf.node_id WHERE n.id IS NULL"
        ).fetchone()[0]

        self.assertEqual(null_source, 0)
        self.assertEqual(null_node, 0)
        self.assertEqual(orphan_nodes, 0)

        risks = self.conn.execute(
            "SELECT subject, fact, project FROM profile_facts WHERE category = 'risk_or_contradiction'"
        ).fetchall()
        self.assertGreaterEqual(len(risks), 2)
        risk_projects = {r["project"] for r in risks}
        self.assertIn("atlas-api", risk_projects)
        self.assertIn("nova-web", risk_projects)

    def test_cross_project_edges_and_zero_external_leaks(self) -> None:
        cross = self.conn.execute(
            "SELECT source_project, target_project FROM edges WHERE is_cross_project = 1"
        ).fetchall()
        self.assertGreater(len(cross), 0)
        for row in cross:
            self.assertNotEqual(row["source_project"], "(external)")
            self.assertNotEqual(row["target_project"], "(external)")
            self.assertNotEqual(row["source_project"], row["target_project"])

    def test_graph_math_and_meta_invariants(self) -> None:
        meta = dict(self.conn.execute("SELECT key, value FROM meta").fetchall())
        self.assertEqual(meta["graph_sha256"], self.graph_sha256)
        self.assertEqual(int(meta["node_count"]), len(self.graph["nodes"]))
        self.assertEqual(int(meta["edge_count"]), len(self.graph["links"]))
        self.assertEqual(int(meta["hyperedge_count"]), len(self.graph["hyperedges"]))

        sum_degrees = self.conn.execute("SELECT SUM(degree) FROM nodes").fetchone()[0]
        edge_count = self.conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        self.assertEqual(sum_degrees, 2 * edge_count)

    def test_graphify_out_has_no_stray_temp_or_wal_files(self) -> None:
        stray = [
            p.name
            for p in self.ws.graphify_dir.iterdir()
            if p.name.endswith((".tmp", "-wal", "-shm", ".db-journal"))
        ]
        self.assertEqual(stray, [], f"Stray temp/WAL files: {stray}")

    def test_double_rebuild_identical_counts_and_mode_600(self) -> None:
        ws2 = create_temp_workspace(write_config=True, owner_name="Ada Example")
        try:
            cfg2 = resolve_config(workspace=ws2.root)
            s1 = build_db(cfg2)
            s2 = build_db(cfg2)
            self.assertEqual(s1["nodes"], s2["nodes"])
            self.assertEqual(s1["edges"], s2["edges"])
            self.assertEqual(s1["profile_facts"], s2["profile_facts"])
            self.assertEqual(stat.S_IMODE(ws2.db_path.stat().st_mode), 0o600)
        finally:
            ws2.cleanup()

    def test_all_six_llm_views(self) -> None:
        # 1. v_project_summary excludes (external)
        proj_rows = self.conn.execute("SELECT project FROM v_project_summary").fetchall()
        self.assertNotIn("(external)", [r["project"] for r in proj_rows])
        self.assertIn("atlas-api", [r["project"] for r in proj_rows])

        # 2. v_god_nodes has Ada Example near top
        god_rows = self.conn.execute("SELECT label, degree FROM v_god_nodes LIMIT 10").fetchall()
        self.assertGreater(len(god_rows), 0)
        self.assertIn("Ada Example", [r["label"] for r in god_rows])

        # 3. v_cross_project_links excludes (external)
        cross_rows = self.conn.execute(
            "SELECT source_project, target_project FROM v_cross_project_links"
        ).fetchall()
        self.assertGreater(len(cross_rows), 0)
        for r in cross_rows:
            self.assertNotEqual(r["source_project"], "(external)")
            self.assertNotEqual(r["target_project"], "(external)")

        # 4. v_about_me
        about_rows = self.conn.execute("SELECT category, subject, fact FROM v_about_me").fetchall()
        self.assertGreater(len(about_rows), 0)

        # 5. v_open_risks_and_contradictions
        risk_rows = self.conn.execute(
            "SELECT subject, project FROM v_open_risks_and_contradictions"
        ).fetchall()
        self.assertGreaterEqual(len(risk_rows), 2)

        # 6. v_node_neighborhood
        nb_rows = self.conn.execute(
            "SELECT source_label, relation, target_label FROM v_node_neighborhood LIMIT 10"
        ).fetchall()
        self.assertGreater(len(nb_rows), 0)


if __name__ == "__main__":
    unittest.main()
