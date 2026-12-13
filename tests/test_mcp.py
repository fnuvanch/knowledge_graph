"""Tests for brain_graph_mcp.mcp (ported from test_mcp_server.py)."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
import unittest
from pathlib import Path
from typing import Any

from brain_graph_mcp.builder import build_db
from brain_graph_mcp.config import resolve_config
from brain_graph_mcp.mcp import MAX_RESPONSE_CHARS, RESOURCES, SERVER_NAME, TOOLS
from tests.fixture_workspace import create_temp_workspace

REPO_ROOT = Path(__file__).resolve().parents[1]


class MCPStdioClient:
    """Line-delimited JSON-RPC 2.0 client over subprocess stdin/stdout."""

    def __init__(self, env_overrides: dict[str, str], workspace: Path) -> None:
        env = os.environ.copy()
        src_path = str(REPO_ROOT / "src")
        env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
        env.update(env_overrides)
        self.proc = subprocess.Popen(
            [sys.executable, "-B", "-m", "brain_graph_mcp", "serve", "--workspace", str(workspace)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._next_id = 1

    def send_json(self, payload: Any) -> None:
        assert self.proc.stdin is not None
        line = json.dumps(payload, allow_nan=False) + "\n"
        self.proc.stdin.write(line.encode("utf-8"))
        self.proc.stdin.flush()

    def read_json(self, timeout: float = 10.0) -> Any:
        assert self.proc.stdout is not None
        rlist, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not rlist:
            raise TimeoutError("Timed out waiting for MCP server response line")
        raw = self.proc.stdout.readline()
        if not raw:
            raise EOFError("MCP server closed stdout unexpectedly")
        return json.loads(raw.decode("utf-8"))

    def request(self, method: str, params: dict[str, Any] | None = None, *, req_id: Any = None) -> Any:
        rid = self._next_id if req_id is None else req_id
        if req_id is None:
            self._next_id += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_json(msg)
        return self.read_json()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.send_json(msg)

    def assert_no_stdout_output(self, wait_seconds: float = 0.1) -> None:
        assert self.proc.stdout is not None
        rlist, _, _ = select.select([self.proc.stdout], [], [], wait_seconds)
        if rlist:
            data = self.proc.stdout.readline()
            raise AssertionError(f"Expected no stdout output, got: {data!r}")

    def initialize(self, protocol_version: str = "2025-06-18") -> Any:
        return self.request(
            "initialize",
            {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        )

    def close(self) -> tuple[int, str, bytes]:
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        assert self.proc.stderr is not None
        if not self.proc.stdin.closed:
            self.proc.stdin.close()
        rc = self.proc.wait(timeout=10)
        trailing = self.proc.stdout.read()
        stderr_txt = self.proc.stderr.read().decode("utf-8", errors="replace")
        return rc, stderr_txt, trailing


class TestMCPLifecycleAndTools(unittest.TestCase):
    """Verify MCP 2025-06-18 compliance, 12 tools, 4 resources, security, staleness, and hot-swap."""

    def setUp(self) -> None:
        self.ws = create_temp_workspace(write_config=True, owner_name="Ada Example")
        self.config = resolve_config(workspace=self.ws.root)
        build_db(self.config)
        self.env = {
            "BRAIN_GRAPH_WORKSPACE": str(self.ws.root),
            "BRAIN_GRAPH_DB": str(self.ws.db_path),
            "BRAIN_MEMORIES_MD": str(self.ws.memories_md),
            "BRAIN_MEMORIES_DB": str(self.ws.memories_db),
        }

    def tearDown(self) -> None:
        self.ws.cleanup()

    def _client(self) -> MCPStdioClient:
        return MCPStdioClient(self.env, self.ws.root)

    def test_lifecycle_gating_before_initialize_and_ping_allowed(self) -> None:
        client = self._client()
        try:
            ping_before = client.request("ping", req_id=0)
            self.assertEqual(ping_before, {"jsonrpc": "2.0", "id": 0, "result": {}})

            for method, params in [
                ("tools/list", None),
                ("tools/call", {"name": "brain_schema", "arguments": {}}),
                ("resources/list", None),
                ("resources/read", {"uri": "brain://about"}),
            ]:
                with self.subTest(pre_init_method=method):
                    resp = client.request(method, params)
                    self.assertEqual(resp["error"]["code"], -32002)

            init_resp = client.initialize("2025-06-18")
            self.assertNotIn("error", init_resp)
            client.notify("notifications/initialized")
            client.assert_no_stdout_output(0.1)

            tools_resp = client.request("tools/list", req_id=0)
            self.assertEqual(tools_resp["id"], 0)
            self.assertEqual(len(tools_resp["result"]["tools"]), 12)
        finally:
            rc, stderr, trailing = client.close()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(trailing, b"")

    def test_strict_request_id_validation(self) -> None:
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")
            self.assertEqual(client.request("ping", req_id=0)["id"], 0)
            for bad_id in [None, True, False, [], {}, 1.5]:
                with self.subTest(bad_id=bad_id):
                    client.send_json({"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
                    resp = client.read_json()
                    self.assertIsNone(resp["id"])
                    self.assertEqual(resp["error"]["code"], -32600)
        finally:
            rc, stderr, trailing = client.close()
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(trailing, b"")

    def test_initialize_protocol_version_negotiation_and_2025_06_18_fallback(self) -> None:
        for client_ver, expected_ver in [
            ("2025-06-18", "2025-06-18"),
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("2099-01-01", "2025-06-18"),
            ("", "2025-06-18"),
        ]:
            with self.subTest(client_version=client_ver):
                client = self._client()
                try:
                    params: dict[str, Any] = {"capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}}
                    if client_ver:
                        params["protocolVersion"] = client_ver
                    resp = client.request("initialize", params)
                    self.assertEqual(resp["result"]["protocolVersion"], expected_ver)
                    self.assertEqual(resp["result"]["serverInfo"]["name"], SERVER_NAME)
                finally:
                    rc, stderr, trailing = client.close()
                self.assertEqual(rc, 0)
                self.assertEqual(stderr, "")
                self.assertEqual(trailing, b"")

    def test_batch_rejection_in_2025_06_18_vs_acceptance_in_2025_03_26(self) -> None:
        c_new = self._client()
        try:
            c_new.initialize("2025-06-18")
            c_new.notify("notifications/initialized")
            c_new.send_json([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
            err = c_new.read_json()
            self.assertEqual(err["error"]["code"], -32600)
        finally:
            c_new.close()

        c_old = self._client()
        try:
            c_old.initialize("2025-03-26")
            c_old.notify("notifications/initialized")
            c_old.send_json([
                {"jsonrpc": "2.0", "id": 20, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/cancelled"},
                {"jsonrpc": "2.0", "id": 21, "method": "ping"},
            ])
            resps = c_old.read_json()
            self.assertIsInstance(resps, list)
            self.assertEqual([r["id"] for r in resps], [20, 21])
        finally:
            c_old.close()

    def test_tools_list_returns_all_12_tools_with_valid_schemas(self) -> None:
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")
            resp = client.request("tools/list")
            tools = resp["result"]["tools"]
            self.assertEqual(len(tools), 12)
            expected_names = {t["name"] for t in TOOLS}
            self.assertEqual({t["name"] for t in tools}, expected_names)
            for t in tools:
                self.assertIn("inputSchema", t)
                self.assertIn("annotations", t)
        finally:
            client.close()

    def test_all_9_graph_readonly_tools_in_md_and_json_formats(self) -> None:
        calls = [
            ("brain_about", {}),
            ("brain_search", {"query": "useThemeColors"}),
            ("brain_project", {"name": "atlas-api"}),
            ("brain_neighbors", {"target": "Ada Example", "depth": 1}),
            ("brain_path", {"source": "atlas-api", "target": "nova-web"}),
            ("brain_sql", {"query": "SELECT project, node_count FROM v_project_summary LIMIT 5"}),
            ("brain_schema", {}),
            ("brain_read", {"path": "atlas-api/app/main.py", "start_line": 1, "max_lines": 10}),
            ("brain_recent", {"language": "Python", "limit": 5}),
        ]
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")
            for name, args in calls:
                for fmt in ("md", "json"):
                    with self.subTest(tool=name, fmt=fmt):
                        resp = client.request("tools/call", {"name": name, "arguments": {**args, "format": fmt}})
                        res = resp["result"]
                        self.assertFalse(res.get("isError", False), res)
                        text = res["content"][0]["text"]
                        if fmt == "json":
                            json.loads(text)
        finally:
            client.close()

    def test_memory_tools_lifecycle_remember_memories_forget(self) -> None:
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")
            r1 = client.request("tools/call", {
                "name": "brain_remember",
                "arguments": {"content": "Prefer strict MCP tests.", "category": "decision", "project": "atlas-api", "format": "json"},
            })
            mem = json.loads(r1["result"]["content"][0]["text"])["memory"]
            r2 = client.request("tools/call", {
                "name": "brain_memories",
                "arguments": {"query": "strict MCP", "format": "json"},
            })
            hits = json.loads(r2["result"]["content"][0]["text"])["memories"]
            self.assertEqual(len(hits), 1)
            r3 = client.request("tools/call", {
                "name": "brain_forget",
                "arguments": {"memory_id": mem["id"], "format": "json"},
            })
            self.assertEqual(json.loads(r3["result"]["content"][0]["text"])["action"], "forgotten")
        finally:
            client.close()

    def test_resources_list_and_all_4_resources_read(self) -> None:
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")
            rlist = client.request("resources/list")["result"]["resources"]
            self.assertEqual(len(rlist), 4)
            self.assertEqual({r["uri"] for r in rlist}, {r["uri"] for r in RESOURCES})
            for r in RESOURCES:
                with self.subTest(uri=r["uri"]):
                    read_resp = client.request("resources/read", {"uri": r["uri"]})
                    contents = read_resp["result"]["contents"]
                    self.assertGreater(len(contents[0]["text"]), 0)
        finally:
            client.close()

    def test_payload_cap_blob_infinity_and_security_resilience(self) -> None:
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")

            # Payload cap with many rows exceeding 32,000 chars
            big_sql = (
                "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM r WHERE n < 500) "
                "SELECT n, 'padding_text_to_exceed_payload_cap_cleanly_across_rows_0123456789abcdef' AS msg FROM r"
            )
            resp_md = client.request("tools/call", {"name": "brain_sql", "arguments": {"query": big_sql, "limit": 500, "format": "md"}})
            txt_md = resp_md["result"]["content"][0]["text"]
            self.assertLessEqual(len(txt_md), MAX_RESPONSE_CHARS + 200)
            self.assertIn("Truncated", txt_md)

            resp_json = client.request("tools/call", {"name": "brain_sql", "arguments": {"query": big_sql, "limit": 500, "format": "json"}})
            env_json = json.loads(resp_json["result"]["content"][0]["text"])
            self.assertTrue(env_json["truncated"])

            # Blocked .env read returns isError=True
            env_read = client.request("tools/call", {"name": "brain_read", "arguments": {"path": ".env"}})
            self.assertTrue(env_read["result"]["isError"])

            # Non-object arguments returns -32602
            bad_args = client.request("tools/call", {"name": "brain_about", "arguments": ["not-an-object"]})
            self.assertEqual(bad_args["error"]["code"], -32602)
        finally:
            client.close()

    def test_staleness_warning_banner_and_hotswap(self) -> None:
        client = self._client()
        try:
            client.initialize("2025-06-18")
            client.notify("notifications/initialized")

            # Modify graph.json -> brain_about warns stale
            data = json.loads(self.ws.graph_json.read_text(encoding="utf-8"))
            data["nodes"].append({"id": "new_hot_node", "label": "HotSwapNode", "file_type": "concept", "source_file": "README.md"})
            self.ws.graph_json.write_text(json.dumps(data), encoding="utf-8")

            about_stale = client.request("tools/call", {"name": "brain_about", "arguments": {"format": "md"}})
            self.assertIn("stale", about_stale["result"]["content"][0]["text"].lower())

            # Rebuild DB atomically while MCP server is running -> hot-swap visible without restart!
            build_db(self.config)
            search_hot = client.request("tools/call", {"name": "brain_search", "arguments": {"query": "HotSwapNode", "format": "json"}})
            nodes = json.loads(search_hot["result"]["content"][0]["text"])["nodes"]
            self.assertTrue(any(n["id"] == "new_hot_node" for n in nodes))
        finally:
            client.close()

    def test_readme_documents_all_12_tools_and_4_resources(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for t in TOOLS:
            self.assertIn(t["name"], readme)
        for r in RESOURCES:
            self.assertIn(r["uri"], readme)


if __name__ == "__main__":
    unittest.main()
