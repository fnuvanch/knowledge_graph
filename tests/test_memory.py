"""Tests for brain_graph_mcp.memory (ported from test_memory_store.py)."""

from __future__ import annotations

import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from brain_graph_mcp.memory import (
    MAX_CONTENT_CHARS,
    MemoryStore,
    MemoryValidationError,
    VALID_CATEGORIES,
    format_memories_md,
    resolve_memory_paths,
)


class TestMemoryStoreCRUDAndLifecycle(unittest.TestCase):
    """Verify create, in-place update, category move, supersede, forget, list, and stats."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bg_mem_crud_")
        self.tmp_dir = Path(self._tmp.name)
        self.md_path = self.tmp_dir / "memories.md"
        self.db_path = self.tmp_dir / "brain_memories.db"
        self.store = MemoryStore(md_path=self.md_path, db_path=self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_init_create_update_category_move_supersede_and_forget(self) -> None:
        created = self.store.init_memories_file()
        self.assertTrue(created)
        self.assertFalse(self.store.init_memories_file())
        self.assertEqual(self.store.stats()["total"], 0)
        self.assertEqual(stat.S_IMODE(self.db_path.stat().st_mode), 0o600)

        r1 = self.store.remember(
            content="Prefer concise responses with file links and minimal fluff.",
            category="preference",
            subject="Response Style",
            project="atlas-api",
            tags=["style", "concise"],
        )
        self.assertEqual(r1["action"], "created")
        m1 = r1["memory"]
        self.assertTrue(m1["id"].startswith("mem_"))
        self.assertEqual(m1["category"], "preference")
        self.assertEqual(m1["subject"], "Response Style")
        self.assertEqual(m1["project"], "atlas-api")
        self.assertEqual(m1["tags"], ["style", "concise"])
        self.assertEqual(self.store.stats()["total"], 1)

        md_text = self.md_path.read_text(encoding="utf-8")
        self.assertIn("## Preferences", md_text)
        self.assertIn(f"`[{m1['id']}]`", md_text)

        # In-place update (same category)
        r2 = self.store.remember(
            content="Prefer concise markdown responses with clickable file links.",
            category="preference",
            subject="Response Style",
            project="atlas-api",
            tags=["style", "markdown"],
            memory_id=m1["id"],
        )
        self.assertEqual(r2["action"], "updated")
        self.assertEqual(r2["memory"]["id"], m1["id"])
        self.assertEqual(r2["memory"]["created_at"], m1["created_at"])
        self.assertEqual(self.store.stats()["total"], 1)

        # In-place update with category move
        r3 = self.store.remember(
            content="Standardized on concise markdown responses with file:// links.",
            category="decision",
            subject="Response Style Standard",
            project="atlas-api",
            tags=["decision"],
            memory_id=m1["id"],
        )
        self.assertEqual(r3["action"], "updated")
        self.assertEqual(r3["memory"]["id"], m1["id"])
        self.assertEqual(r3["memory"]["category"], "decision")
        stats_after_move = self.store.stats()
        self.assertEqual(stats_after_move["total"], 1)
        self.assertEqual(stats_after_move["by_category"]["preference"], 0)
        self.assertEqual(stats_after_move["by_category"]["decision"], 1)

        # Supersede replaces old ID with a new ID
        r4 = self.store.remember(
            content="Always include clickable file:// links and exact test counts.",
            category="decision",
            subject="Verification Reporting",
            project="atlas-api",
            supersedes=m1["id"],
        )
        self.assertEqual(r4["action"], "superseded")
        self.assertEqual(r4["superseded_id"], m1["id"])
        new_id = r4["memory"]["id"]
        self.assertNotEqual(new_id, m1["id"])
        listed = self.store.list_memories()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], new_id)

        # Forget
        fgt = self.store.forget(new_id)
        self.assertEqual(fgt["action"], "forgotten")
        self.assertEqual(fgt["memory_id"], new_id)
        self.assertEqual(self.store.stats()["total"], 0)
        self.assertEqual(self.store.list_memories(), [])
        self.assertNotIn(new_id, self.md_path.read_text(encoding="utf-8"))

        # Error cases
        with self.assertRaises(MemoryValidationError):
            self.store.forget("mem_does_not_exist")
        with self.assertRaises(MemoryValidationError):
            self.store.remember("x", memory_id="mem_does_not_exist")
        with self.assertRaises(MemoryValidationError):
            self.store.remember("x", supersedes="mem_does_not_exist")
        with self.assertRaises(MemoryValidationError):
            self.store.remember("x", memory_id="mem_a", supersedes="mem_b")
        with self.assertRaises(MemoryValidationError):
            self.store.remember("x", category="invalid_cat")
        with self.assertRaises(MemoryValidationError):
            self.store.remember("   ")
        with self.assertRaises(MemoryValidationError):
            self.store.remember("x" * (MAX_CONTENT_CHARS + 1))
        with self.assertRaises(MemoryValidationError):
            self.store.list_memories(limit=0)
        with self.assertRaises(MemoryValidationError):
            self.store.list_memories(limit=True)  # type: ignore[arg-type]

    def test_list_filters_and_markdown_formatting(self) -> None:
        self.store.remember("Alpha note", category="project_note", subject="Alpha", project="atlas_api")
        self.store.remember("Beta goal", category="goal", subject="Beta", project="nova-web")
        self.store.remember("Gamma fact", category="fact", subject="Gamma", project="atlas api")

        all_items = self.store.list_memories()
        self.assertEqual(len(all_items), 3)

        goals = self.store.list_memories(category="goal")
        self.assertEqual([m["subject"] for m in goals], ["Beta"])

        atlas_items = self.store.list_memories(project="atlas-api")
        self.assertEqual(len(atlas_items), 2)

        md = format_memories_md(all_items, title="Test Memories")
        self.assertIn("# Test Memories", md)
        self.assertIn("3 memories", md)
        self.assertIn("Alpha note", md)
        self.assertIn("_No saved memories found._", format_memories_md([]))


class TestMemoryStoreSearch(unittest.TestCase):
    """Verify FTS5 search including camelCase/snake_case, possessives, and LIKE escaping."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bg_mem_search_")
        self.tmp_dir = Path(self._tmp.name)
        self.store = MemoryStore(
            md_path=self.tmp_dir / "memories.md",
            db_path=self.tmp_dir / "brain_memories.db",
        )
        self.store.remember(
            content="Nova Web palette hook useThemeColors manages light and dark themes.",
            category="project_note",
            subject="useThemeColors Hook",
            project="nova-web",
            tags=["theme", "frontend"],
        )
        self.store.remember(
            content="Ada prefers SQLite WAL avoidance and 100% deterministic rebuilds.",
            category="preference",
            subject="Ada Build Standard",
            project="field-notes",
            tags=["sqlite"],
        )
        self.store.remember(
            content="Atlas API function build_report validates snapshot_read_isolation.",
            category="decision",
            subject="Report Pipeline",
            project="atlas-api",
        )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_camelcase_snakecase_possessive_and_like_escaping(self) -> None:
        for q in ("use_theme_colors", "theme colors", "useThemeColors"):
            with self.subTest(query=q):
                hits = self.store.search(q)
                self.assertGreater(len(hits), 0)
                self.assertEqual(hits[0]["subject"], "useThemeColors Hook")

        for q in ("buildReport", "build report", "snapshotReadIsolation"):
            with self.subTest(query=q):
                hits = self.store.search(q)
                self.assertGreater(len(hits), 0)
                self.assertEqual(hits[0]["subject"], "Report Pipeline")

        poss_hits = self.store.search("Ada's deterministic")
        self.assertGreater(len(poss_hits), 0)
        self.assertEqual(poss_hits[0]["subject"], "Ada Build Standard")

        pct_hits = self.store.search("%")
        self.assertEqual(len(pct_hits), 1)
        self.assertIn("%", pct_hits[0]["content"])

        und_hits = self.store.search("_")
        self.assertEqual(len(und_hits), 1)
        self.assertEqual(und_hits[0]["subject"], "Report Pipeline")

        scoped = self.store.search("theme", category="project_note", project="nova-web")
        self.assertEqual(len(scoped), 1)
        empty_scoped = self.store.search("theme", category="goal")
        self.assertEqual(empty_scoped, [])


class TestMemoryStoreSecretGuardrail(unittest.TestCase):
    """Verify all secret patterns are refused across content, subject, project, and tags."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bg_mem_secrets_")
        self.tmp_dir = Path(self._tmp.name)
        self.md_path = self.tmp_dir / "memories.md"
        self.db_path = self.tmp_dir / "brain_memories.db"
        self.store = MemoryStore(md_path=self.md_path, db_path=self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_blocks_all_secret_patterns_without_writing_to_disk(self) -> None:
        secret_samples = [
            ("openai_sk", "Use key " + "sk-" + "proj-AbCdEf1234567890GhIjKlMnOpQr"),
            ("openai_legacy_sk", "Token " + "sk-" + "1234567890abcdefghij1234567890"),
            ("google_aiza", "Maps key " + "AIza" + "SyD1234567890abcdefghijkLMNOPQ"),
            ("github_ghp", "PAT " + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"),
            ("aws_akia", "AWS " + "AKIA" + "IOSFODNN7EXAMPLE"),
            ("slack_xoxb", "Slack " + "xoxb-" + "123456789012-123456789012-abcdefgh"),
            (
                "jwt",
                "Bearer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
                + "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
                + "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            ),
            ("pem_private_key", "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA"),
            ("postgres_url", "DB=" + "postgresql://" + "admin:Sup3rS3cret!@db.internal:5432/app"),
        ]

        for label, payload in secret_samples:
            with self.subTest(secret_kind=label):
                with self.assertRaises(MemoryValidationError) as ctx:
                    self.store.remember(content=payload, category="fact")
                self.assertIn("secret", str(ctx.exception).lower())

        fake_ghp = "ghp_" + "9876543210zyxwvutsrqponmlkjihgfedcba"
        with self.assertRaises(MemoryValidationError):
            self.store.remember(content="Normal content", subject=fake_ghp)
        with self.assertRaises(MemoryValidationError):
            self.store.remember(content="Normal content", project=fake_ghp)
        with self.assertRaises(MemoryValidationError):
            self.store.remember(content="Normal content", tags=[fake_ghp])

        self.assertFalse(self.md_path.exists())
        self.assertEqual(self.store.stats()["total"], 0)


class TestObsidianManualSyncAndProsePreservation(unittest.TestCase):
    """Verify manual Obsidian additions, edits, deletions auto-sync and custom prose survives agent writes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bg_mem_obs_")
        self.tmp_dir = Path(self._tmp.name)
        self.md_path = self.tmp_dir / "memories.md"
        self.db_path = self.tmp_dir / "brain_memories.db"
        self.store = MemoryStore(md_path=self.md_path, db_path=self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_manual_obsidian_add_edit_delete_and_custom_prose_preservation(self) -> None:
        custom_md = (
            "---\n"
            "title: Brain Memories\n"
            "type: brain-memories\n"
            "updated_at: 2026-12-01T00:00:00Z\n"
            "custom_vault_key: keep-me\n"
            "---\n\n"
            "# Brain Memories\n\n"
            "> [!note] Personal Obsidian Callout\n"
            "> Keep this callout untouched across agent edits.\n\n"
            "## Preferences\n"
            "- **Coffee**: Prefers single-origin pour over #ritual #morning\n"
            "- Plain dark mode bullet added manually in Obsidian\n\n"
            "```markdown\n"
            "- This bullet inside a code fence MUST NOT be parsed as a memory\n"
            "```\n\n"
            "## Facts\n\n"
            "## Custom Scratchpad\n"
            "Freeform human paragraph that must never be clobbered.\n"
        )
        self.md_path.write_text(custom_md, encoding="utf-8")

        items = self.store.list_memories()
        self.assertEqual(len(items), 2)
        self.assertTrue(all(m["id"].startswith("mem_obs_") for m in items))
        self.assertTrue(all(m["source"] == "obsidian" for m in items))

        coffee = [m for m in items if m["subject"] == "Coffee"][0]
        self.assertIn("pour over", coffee["content"])
        self.assertEqual(coffee["tags"], ["ritual", "morning"])

        found_coffee = self.store.search("single-origin")
        self.assertEqual(len(found_coffee), 1)
        self.assertEqual(found_coffee[0]["id"], coffee["id"])

        added = self.store.remember(
            content="Agent remembered SQLite WAL must stay disabled.",
            category="fact",
            subject="SQLite Mode",
            project="atlas-api",
        )
        agent_id = added["memory"]["id"]
        after_agent_md = self.md_path.read_text(encoding="utf-8")
        self.assertIn("custom_vault_key: keep-me", after_agent_md)
        self.assertIn("> [!note] Personal Obsidian Callout", after_agent_md)
        self.assertIn("Freeform human paragraph that must never be clobbered.", after_agent_md)
        self.assertIn("This bullet inside a code fence MUST NOT be parsed as a memory", after_agent_md)
        self.assertEqual(self.store.stats()["total"], 3)

        edited_md = after_agent_md.replace(
            "Agent remembered SQLite WAL must stay disabled.",
            "Human edited in Obsidian: SQLite journal_mode=DELETE only.",
        ).replace(
            "- Plain dark mode bullet added manually in Obsidian\n",
            "",
        )
        self.md_path.write_text(edited_md, encoding="utf-8")
        future = time.time() + 5
        os.utime(self.md_path, (future, future))

        synced_items = self.store.list_memories()
        self.assertEqual(len(synced_items), 2)
        edited_rec = [m for m in synced_items if m["id"] == agent_id][0]
        self.assertIn("Human edited in Obsidian", edited_rec["content"])
        self.assertEqual(self.store.search("dark"), [])
        self.assertEqual(len(self.store.search("journal_mode")), 1)


class TestMemoryStoreConcurrencyPermissionsAndEnv(unittest.TestCase):
    """Verify thread-safe concurrent writes, 0o600 DB permissions, zero stray files, and env resolution."""

    def test_concurrent_multithreaded_writes_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_mem_conc_") as tmpdir:
            tmp_dir = Path(tmpdir)
            md_path = tmp_dir / "memories.md"
            db_path = tmp_dir / "brain_memories.db"

            n_threads = 10
            errors: list[BaseException] = []
            created_ids: list[str] = []
            id_lock = threading.Lock()
            barrier = threading.Barrier(n_threads)

            def _worker(idx: int) -> None:
                try:
                    st = MemoryStore(md_path=md_path, db_path=db_path)
                    barrier.wait(timeout=5.0)
                    res = st.remember(
                        content=f"Concurrent memory payload number {idx} for thread safety verification.",
                        category=VALID_CATEGORIES[idx % len(VALID_CATEGORIES)],
                        subject=f"Worker {idx}",
                        project="atlas-api",
                        tags=[f"t{idx}"],
                    )
                    with id_lock:
                        created_ids.append(res["memory"]["id"])
                except BaseException as exc:
                    with id_lock:
                        errors.append(exc)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30.0)

            self.assertEqual(errors, [], f"Concurrent writes raised errors: {errors}")
            self.assertEqual(len(created_ids), n_threads)
            self.assertEqual(len(set(created_ids)), n_threads)

            verify_store = MemoryStore(md_path=md_path, db_path=db_path)
            all_items = verify_store.list_memories(limit=50)
            self.assertEqual(len(all_items), n_threads)
            self.assertEqual({m["id"] for m in all_items}, set(created_ids))

            self.assertEqual(stat.S_IMODE(db_path.stat().st_mode), 0o600)
            stray = [p.name for p in tmp_dir.iterdir() if p.name.endswith((".tmp", "-wal", "-shm"))]
            self.assertEqual(stray, [], f"Leftover temp/WAL files: {stray}")

    def test_resolve_memory_paths_custom_md_never_targets_default_db(self) -> None:
        with tempfile.TemporaryDirectory(prefix="bg_mem_env_") as tmpdir:
            custom_md = Path(tmpdir) / "my_notes.md"
            orig_md = os.environ.get("BRAIN_MEMORIES_MD")
            orig_db = os.environ.get("BRAIN_MEMORIES_DB")
            try:
                os.environ["BRAIN_MEMORIES_MD"] = str(custom_md)
                os.environ.pop("BRAIN_MEMORIES_DB", None)
                rmd, rdb = resolve_memory_paths()
                self.assertEqual(rmd, custom_md.resolve())
                self.assertEqual(rdb, (Path(tmpdir) / "brain_memories.db").resolve())
            finally:
                if orig_md is not None:
                    os.environ["BRAIN_MEMORIES_MD"] = orig_md
                else:
                    os.environ.pop("BRAIN_MEMORIES_MD", None)
                if orig_db is not None:
                    os.environ["BRAIN_MEMORIES_DB"] = orig_db
                else:
                    os.environ.pop("BRAIN_MEMORIES_DB", None)


if __name__ == "__main__":
    unittest.main()
