"""Unified CLI entrypoint (``brain-graph``) for brain-graph-mcp."""

from __future__ import annotations

import argparse
import importlib.resources
import json
import shlex
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import __version__
from .builder import build_db
from .config import init_workspace, resolve_config
from .installer import VALID_CLIENTS, install_client
from .mcp import BrainMCPServer
from .memory import MemoryStore, MemoryValidationError, VALID_CATEGORIES, format_memories_md
from .query import (
    BrainGraphDB,
    FileAccessError,
    QueryTimeoutError,
    ReadOnlySQLError,
    format_about_md,
    format_neighbors_md,
    format_path_md,
    format_project_md,
    format_read_md,
    format_recent_md,
    format_schema_md,
    format_search_md,
    format_sql_md,
    safe_json_dumps,
)


def _add_common_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", default=None, help="Workspace root directory")
    parser.add_argument("--config", default=None, help="Path to brain-graph.json")


def _cmd_init(args: argparse.Namespace) -> int:
    result = init_workspace(
        args.workspace,
        owner_name=args.owner,
        obsidian_vault=args.vault,
        force=args.force,
    )
    ws_abs = result["workspace"]
    ws_quoted = shlex.quote(ws_abs)
    action = "Overwrote" if result["overwritten"] else "Created"
    clients_str = "|".join(VALID_CLIENTS)

    if result["obsidian_vault"]:
        vault_desc = f"{result['obsidian_vault_config']}" + (
            " (auto-detected)" if result["obsidian_auto_detected"] else ""
        )
    else:
        vault_desc = f"none detected (memories will be stored at {result['memories_md']})"

    lines = [
        f"{action} brain-graph config: {result['config_path']}",
        f"- Workspace: {ws_abs}",
        f"- Owner: {result['owner'] or 'not set (optional — pass --owner or edit brain-graph.json)'}",
        f"- Obsidian vault: {vault_desc}",
        "",
        "Next steps:",
    ]
    if result["graph_exists"]:
        lines.append(
            f"1. Graphify knowledge graph detected at {result['graph_path']} "
            "(optional refresh: graphify .)"
        )
    else:
        lines.extend(
            [
                "1. Generate your Graphify knowledge graph (graphify-out/graph.json not found yet):",
                f"   cd {ws_quoted} && graphify .",
            ]
        )
    lines.extend(
        [
            "2. Build the local SQLite + FTS5 knowledge database:",
            f"   brain-graph build --workspace {ws_quoted}",
            f"3. Install into your MCP client ({clients_str}):",
            f"   brain-graph install --client <{clients_str}> --workspace {ws_quoted}",
        ]
    )
    print("\n".join(lines))
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        workspace=args.workspace,
        db_path=args.out,
        graph_path=args.graph,
        config_path=args.config,
    )
    summary = build_db(cfg)
    print(safe_json_dumps(summary, indent=2))
    return 0


def _cmd_query(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        workspace=args.workspace,
        db_path=args.db,
        config_path=args.config,
    )
    fmt = args.format
    with BrainGraphDB(db_path=cfg.db_path, workspace_root=cfg.workspace, config=cfg) as db:
        qcmd = args.query_command
        if qcmd == "about":
            data = db.about()
            md = format_about_md(data)
        elif qcmd == "search":
            data = db.search(args.query, limit=args.limit, project=args.project, file_type=args.file_type)
            md = format_search_md(data)
        elif qcmd == "project":
            data = db.project(args.name)
            md = format_project_md(data)
        elif qcmd == "neighbors":
            data = db.neighbors(args.id_or_label, depth=args.depth, limit=args.limit)
            md = format_neighbors_md(data)
        elif qcmd == "path":
            data = db.path(args.src, args.dst, max_depth=args.max_depth, include_external=args.include_external)
            md = format_path_md(data)
        elif qcmd == "sql":
            data = db.sql(args.query, limit=args.limit)
            md = format_sql_md(data)
        elif qcmd == "schema":
            data = db.schema()
            md = format_schema_md(data)
        elif qcmd == "read":
            data = db.read_file(args.path, start_line=args.start_line, max_lines=args.max_lines, max_bytes=args.max_bytes)
            md = format_read_md(data)
        elif qcmd == "recent":
            data = db.recent(since=args.since, language=args.language, status=args.status, limit=args.limit)
            md = format_recent_md(data)
        else:
            raise ValueError(f"Unknown query subcommand: {qcmd}")

    print(safe_json_dumps(data, indent=2) if fmt == "json" else md)
    return 0


def _cmd_memory(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        workspace=args.workspace,
        memories_md=args.memories_md,
        memories_db=args.memories_db,
        config_path=args.config,
    )
    store = MemoryStore(md_path=cfg.memories_md, db_path=cfg.memories_db, config=cfg)
    mcmd = args.memory_command
    if mcmd == "remember":
        res = store.remember(
            args.content,
            category=args.category,
            subject=args.subject,
            project=args.project,
            tags=args.tags,
            memory_id=args.id,
            supersedes=args.supersedes,
        )
        print(safe_json_dumps(res, indent=2))
    elif mcmd == "forget":
        res = store.forget(memory_id=args.id, query=args.query, project=args.project)
        print(safe_json_dumps(res, indent=2))
    elif mcmd == "list":
        items = store.list_memories(category=args.category, project=args.project, limit=args.limit)
        if args.format == "json":
            print(safe_json_dumps({"count": len(items), "memories": items}, indent=2))
        else:
            print(format_memories_md(items))
    elif mcmd == "search":
        items = store.search(args.query, limit=args.limit, category=args.category, project=args.project)
        if args.format == "json":
            print(safe_json_dumps({"query": args.query, "count": len(items), "memories": items}, indent=2))
        else:
            print(format_memories_md(items, title=f"Memory Search: {args.query}"))
    else:
        raise ValueError(f"Unknown memory subcommand: {mcmd}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = resolve_config(
        workspace=args.workspace,
        db_path=args.db,
        memories_md=args.memories_md,
        memories_db=args.memories_db,
        config_path=args.config,
    )
    server = BrainMCPServer(
        db_path=cfg.db_path,
        workspace=cfg.workspace,
        memories_md=cfg.memories_md,
        memories_db=cfg.memories_db,
        config=cfg,
        debug=args.debug,
    )
    return server.serve_stdio()


def check_fts5_available() -> bool:
    """Return True if the linked SQLite library supports the FTS5 extension."""
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE _brain_graph_fts5_probe USING fts5(content)")
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def collect_status(
    *,
    workspace: str | Path | None = None,
    db_path: str | Path | None = None,
    memories_md: str | Path | None = None,
    memories_db: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Collect runtime diagnostics, resolved workspace paths, counts, staleness, and health checks."""
    cfg = resolve_config(
        workspace=workspace,
        db_path=db_path,
        memories_md=memories_md,
        memories_db=memories_db,
        config_path=config_path,
    )

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 10)
    sqlite_ver = sqlite3.sqlite_version
    fts5_ok = check_fts5_available()

    graph_exists = cfg.graph_path.is_file()
    db_exists = cfg.db_path.is_file()
    memories_md_exists = cfg.memories_md.is_file()
    memories_db_exists = cfg.memories_db.is_file()

    info: dict[str, Any] = {
        "version": __version__,
        "runtime": {
            "python_version": py_ver,
            "python_min": "3.10",
            "python_ok": py_ok,
            "sqlite_version": sqlite_ver,
            "fts5_available": fts5_ok,
        },
        "workspace": str(cfg.workspace),
        "config_path": str(cfg.config_path) if cfg.config_path else None,
        "config_exists": cfg.config_path is not None and cfg.config_path.is_file(),
        "graph_path": str(cfg.graph_path),
        "graph_exists": graph_exists,
        "db_path": str(cfg.db_path),
        "db_exists": db_exists,
        "memories_md": str(cfg.memories_md),
        "memories_md_exists": memories_md_exists,
        "memories_db": str(cfg.memories_db),
        "memories_db_exists": memories_db_exists,
        "obsidian_vault": str(cfg.obsidian_vault) if cfg.obsidian_vault else None,
        "obsidian_auto_detected": cfg.obsidian_auto_detected,
        "owner": cfg.owner.name or None,
        "counts": None,
        "staleness": None,
        "memory_stats": None,
    }

    if db_exists:
        try:
            with BrainGraphDB(db_path=cfg.db_path, workspace_root=cfg.workspace, config=cfg) as db:
                meta = db._meta_dict()
                info["counts"] = {
                    "nodes": int(meta.get("node_count", 0)),
                    "edges": int(meta.get("edge_count", 0)),
                    "hyperedges": int(meta.get("hyperedge_count", 0)),
                    "communities": int(meta.get("community_count", 0)),
                    "projects": int(meta.get("project_count", 0)),
                    "facts": int(meta.get("fact_count", 0)),
                    "built_at": meta.get("built_at"),
                }
                info["staleness"] = db.check_staleness()
        except Exception as exc:
            info["db_error"] = str(exc)

    if memories_md_exists or memories_db_exists:
        try:
            store = MemoryStore(md_path=cfg.memories_md, db_path=cfg.memories_db, config=cfg)
            info["memory_stats"] = store.stats()
        except Exception as exc:
            info["memory_error"] = str(exc)
    else:
        info["memory_stats"] = {
            "total": 0,
            "by_category": {cat: 0 for cat in VALID_CATEGORIES},
            "md_path": str(cfg.memories_md),
            "db_path": str(cfg.memories_db),
            "md_exists": False,
            "last_synced": None,
        }

    # Build actionable doctor checks
    ws_quoted = shlex.quote(str(cfg.workspace))
    checks: list[dict[str, Any]] = []
    checks.append(
        {
            "name": "python",
            "status": "ok" if py_ok else "fail",
            "detail": f"Python {py_ver} ({'>= 3.10' if py_ok else 'requires >= 3.10'})",
        }
    )
    checks.append(
        {
            "name": "sqlite_fts5",
            "status": "ok" if fts5_ok else "fail",
            "detail": f"SQLite {sqlite_ver} (FTS5 {'available' if fts5_ok else 'unavailable'})",
        }
    )
    if info["config_exists"]:
        checks.append(
            {
                "name": "config",
                "status": "ok",
                "detail": str(cfg.config_path),
            }
        )
    else:
        checks.append(
            {
                "name": "config",
                "status": "warn",
                "detail": "brain-graph.json not found (using workspace defaults)",
                "hint": f"brain-graph init --workspace {ws_quoted}",
            }
        )
    if graph_exists:
        checks.append({"name": "graph", "status": "ok", "detail": str(cfg.graph_path)})
    else:
        checks.append(
            {
                "name": "graph",
                "status": "fail",
                "detail": f"Missing {cfg.graph_path}",
                "hint": f"cd {ws_quoted} && graphify .",
            }
        )

    is_stale = bool((info["staleness"] or {}).get("stale"))
    if not db_exists:
        checks.append(
            {
                "name": "db",
                "status": "fail",
                "detail": f"Missing {cfg.db_path}",
                "hint": f"brain-graph build --workspace {ws_quoted}",
            }
        )
    elif "db_error" in info:
        checks.append(
            {
                "name": "db",
                "status": "fail",
                "detail": f"Unreadable DB: {info['db_error']}",
                "hint": f"brain-graph build --workspace {ws_quoted}",
            }
        )
    elif is_stale:
        reason = (info["staleness"] or {}).get("reason") or "graph.json is newer than DB"
        checks.append(
            {
                "name": "db",
                "status": "warn",
                "detail": f"Stale ({reason})",
                "hint": f"brain-graph build --workspace {ws_quoted}",
            }
        )
    else:
        checks.append({"name": "db", "status": "ok", "detail": f"Fresh ({cfg.db_path})"})

    if cfg.obsidian_vault is not None:
        vault_note = "auto-detected" if cfg.obsidian_auto_detected else "configured"
        checks.append(
            {
                "name": "obsidian_vault",
                "status": "ok",
                "detail": f"{cfg.obsidian_vault} ({vault_note})",
            }
        )
    else:
        checks.append(
            {
                "name": "obsidian_vault",
                "status": "ok",
                "detail": f"none (memories fallback: {cfg.memories_md})",
            }
        )

    mem_total = (info["memory_stats"] or {}).get("total", 0)
    if "memory_error" in info:
        checks.append(
            {
                "name": "memories_md",
                "status": "warn",
                "detail": f"Error reading memories: {info['memory_error']}",
            }
        )
    elif memories_md_exists:
        checks.append(
            {
                "name": "memories_md",
                "status": "ok",
                "detail": f"{cfg.memories_md} ({mem_total} memories)",
            }
        )
    else:
        checks.append(
            {
                "name": "memories_md",
                "status": "ok",
                "detail": f"{cfg.memories_md} (not created yet — created on first remember)",
            }
        )

    info["checks"] = checks
    info["ready"] = (
        py_ok
        and fts5_ok
        and graph_exists
        and db_exists
        and ("db_error" not in info)
        and not is_stale
    )
    return info


def _cmd_status(args: argparse.Namespace) -> int:
    info = collect_status(
        workspace=args.workspace,
        db_path=args.db,
        memories_md=args.memories_md,
        memories_db=args.memories_db,
        config_path=args.config,
    )

    if args.format == "json":
        print(safe_json_dumps(info, indent=2))
        return 0 if (not args.check or info["ready"]) else 1

    rt = info["runtime"]
    py_status = "ok, >= 3.10" if rt["python_ok"] else "FAIL, requires >= 3.10"
    fts_status = "FTS5: available" if rt["fts5_available"] else "FTS5: MISSING"

    if not info["db_exists"]:
        db_state = "missing"
    elif "db_error" in info:
        db_state = f"error: {info['db_error']}"
    elif info["staleness"] and info["staleness"].get("stale"):
        reason = info["staleness"].get("reason")
        db_state = f"exists, stale ({reason})" if reason else "exists, stale"
    else:
        db_state = "exists, fresh"

    mem_total = (info["memory_stats"] or {}).get("total", 0)
    mem_state = (
        f"exists, {mem_total} memories"
        if info["memories_md_exists"]
        else "not created yet (created on first remember)"
    )

    lines = [
        f"# brain-graph status (v{__version__})",
        f"- **Python:** `{rt['python_version']}` ({py_status})",
        f"- **SQLite:** `{rt['sqlite_version']}` ({fts_status})",
        f"- **Workspace:** `{info['workspace']}`",
        f"- **Config:** `{info['config_path'] or 'none (defaults)'}`",
        f"- **Owner:** `{info['owner'] or 'not configured'}`",
        f"- **Obsidian Vault:** `{info['obsidian_vault'] or 'none'}`"
        + (" (auto-detected)" if info["obsidian_auto_detected"] else ""),
        f"- **Graph JSON:** `{info['graph_path']}` ({'exists' if info['graph_exists'] else 'missing'})",
        f"- **SQLite DB:** `{info['db_path']}` ({db_state})",
        f"- **Memories MD:** `{info['memories_md']}` ({mem_state})",
    ]
    if info["counts"]:
        c = info["counts"]
        lines.append(
            f"- **Counts:** {c['nodes']} nodes, {c['edges']} edges, "
            f"{c['hyperedges']} hyperedges, {c['communities']} communities, "
            f"{c['projects']} projects, {c['facts']} facts (built {c['built_at']})"
        )
    if info["staleness"]:
        st = info["staleness"]
        lines.append(f"- **Stale:** `{st.get('stale')}`" + (f" ({st.get('reason')})" if st.get("reason") else ""))
    if info["memory_stats"]:
        ms = info["memory_stats"]
        lines.append(f"- **Memories:** {ms.get('total', 0)} total")

    action_items = [c for c in info["checks"] if c["status"] != "ok"]
    if info["ready"] and not action_items:
        lines.append("- **Health:** `ok` (all checks passed)")
    elif info["ready"]:
        lines.append("- **Health:** `ok` (ready with optional notices)")
    else:
        lines.append("- **Health:** `needs attention`")
    for item in action_items:
        hint = f" -> `{item['hint']}`" if item.get("hint") else ""
        lines.append(f"  - [{item['status'].upper()}] `{item['name']}`: {item['detail']}{hint}")

    print("\n".join(lines))
    return 0 if (not args.check or info["ready"]) else 1


def _cmd_demo(args: argparse.Namespace) -> int:
    fixture_res = importlib.resources.files("brain_graph_mcp.fixtures").joinpath("demo_graph.json")
    if not fixture_res.is_file():
        print(
            "Demo fixture not found at src/brain_graph_mcp/fixtures/demo_graph.json.",
            file=sys.stderr,
        )
        return 1

    fixture_bytes = fixture_res.read_bytes()
    with tempfile.TemporaryDirectory(prefix="brain_graph_demo_") as tmpdir:
        ws = Path(tmpdir)
        graph_dir = ws / "graphify-out"
        graph_dir.mkdir(parents=True, exist_ok=True)
        graph_path = graph_dir / "graph.json"
        graph_path.write_bytes(fixture_bytes)

        cfg = resolve_config(workspace=ws, graph_path=graph_path)
        summary = build_db(cfg)

        with BrainGraphDB(db_path=cfg.db_path, workspace_root=ws, config=cfg) as db:
            about_data = db.about()
            search_data = db.search(args.query, limit=5)

        if args.format == "json":
            print(
                safe_json_dumps(
                    {
                        "build": summary,
                        "about_projects": [p["project"] for p in about_data.get("projects", [])],
                        "search_query": args.query,
                        "search_hits": len(search_data.get("nodes", [])),
                        "top_nodes": search_data.get("nodes", [])[:5],
                    },
                    indent=2,
                )
            )
        else:
            print(
                f"Demo DB built in temp dir: {summary['nodes']} nodes, "
                f"{summary['edges']} edges, {summary['communities']} communities, "
                f"{summary['projects']} projects."
            )
            print("")
            print(format_search_md(search_data))
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    result = install_client(
        args.client,
        workspace=args.workspace,
        dry_run=args.dry_run,
    )
    if args.dry_run:
        print(safe_json_dumps(result["merged"], indent=2))
    else:
        print(f"Installed 'brain-graph' for {result['client']} -> {result['config_path']}")
        if result["backup_path"]:
            print(f"Backup saved: {result['backup_path']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-graph",
        description="Grounded Graphify SQLite/FTS5 knowledge graph, Obsidian memory store, and MCP server.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize brain-graph.json in a workspace and show next steps")
    p_init.add_argument("--workspace", default=".", help="Workspace root directory (default: .)")
    p_init.add_argument("--owner", default=None, help="Optional workspace owner display name")
    p_init.add_argument(
        "--vault",
        default=None,
        help="Optional Obsidian vault path (auto-detects .obsidian/ if omitted)",
    )
    p_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing brain-graph.json",
    )

    # build
    p_build = sub.add_parser("build", help="Compile graphify-out/graph.json into brain_graph.db")
    _add_common_config_args(p_build)
    p_build.add_argument("--graph", default=None, help="Path to graph.json")
    p_build.add_argument("--out", default=None, help="Output SQLite DB path")

    # query
    p_query = sub.add_parser("query", help="Read-only queries against brain_graph.db")
    _add_common_config_args(p_query)
    p_query.add_argument("--db", default=None, help="Path to brain_graph.db")
    p_query.add_argument("--format", choices=("md", "json"), default="md", help="Output format")
    qsub = p_query.add_subparsers(dest="query_command", required=True)

    qsub.add_parser("about", help="Profile, projects, hubs & risks")
    q_search = qsub.add_parser("search", help="Weighted FTS5 search")
    q_search.add_argument("query")
    q_search.add_argument("--limit", type=int, default=15)
    q_search.add_argument("--project", default=None)
    q_search.add_argument("--type", dest="file_type", default=None)

    q_proj = qsub.add_parser("project", help="Project deep dive")
    q_proj.add_argument("name")

    q_nb = qsub.add_parser("neighbors", help="1- or 2-hop BFS neighborhood")
    q_nb.add_argument("id_or_label")
    q_nb.add_argument("--depth", type=int, choices=(1, 2), default=1)
    q_nb.add_argument("--limit", type=int, default=30)

    q_path = qsub.add_parser("path", help="Shortest BFS path")
    q_path.add_argument("src")
    q_path.add_argument("dst")
    q_path.add_argument("--max-depth", type=int, default=6)
    q_path.add_argument("--include-external", action="store_true")

    q_sql = qsub.add_parser("sql", help="Strict read-only SQL")
    q_sql.add_argument("query")
    q_sql.add_argument("--limit", type=int, default=100)

    qsub.add_parser("schema", help="Schema, views & SQL recipes")

    q_read = qsub.add_parser("read", help="Sandboxed workspace file reader")
    q_read.add_argument("path")
    q_read.add_argument("--start-line", type=int, default=1)
    q_read.add_argument("--max-lines", type=int, default=120)
    q_read.add_argument("--max-bytes", type=int, default=16000)

    q_recent = qsub.add_parser("recent", help="Recent projects & dated nodes")
    q_recent.add_argument("--since", default=None)
    q_recent.add_argument("--language", default=None)
    q_recent.add_argument("--status", default=None)
    q_recent.add_argument("--limit", type=int, default=15)

    # memory
    p_mem = sub.add_parser("memory", help="Manage Obsidian-synced persistent memories")
    _add_common_config_args(p_mem)
    p_mem.add_argument("--memories-md", default=None, help="Path to memories.md")
    p_mem.add_argument("--memories-db", default=None, help="Path to brain_memories.db")
    p_mem.add_argument("--format", choices=("md", "json"), default="md")
    msub = p_mem.add_subparsers(dest="memory_command", required=True)

    m_rem = msub.add_parser("remember", help="Add or update a memory")
    m_rem.add_argument("content")
    m_rem.add_argument("--category", choices=VALID_CATEGORIES, default="fact")
    m_rem.add_argument("--subject", default=None)
    m_rem.add_argument("--project", default=None)
    m_rem.add_argument("--tags", nargs="*", default=None)
    m_rem.add_argument("--id", default=None)
    m_rem.add_argument("--supersedes", default=None)

    m_fgt = msub.add_parser("forget", help="Delete a memory")
    m_fgt.add_argument("--id", default=None)
    m_fgt.add_argument("--query", default=None)
    m_fgt.add_argument("--project", default=None)

    m_lst = msub.add_parser("list", help="List memories")
    m_lst.add_argument("--category", choices=VALID_CATEGORIES, default=None)
    m_lst.add_argument("--project", default=None)
    m_lst.add_argument("--limit", type=int, default=50)

    m_src = msub.add_parser("search", help="Search memories")
    m_src.add_argument("query")
    m_src.add_argument("--category", choices=VALID_CATEGORIES, default=None)
    m_src.add_argument("--project", default=None)
    m_src.add_argument("--limit", type=int, default=20)

    # serve
    p_serve = sub.add_parser("serve", help="Run MCP JSON-RPC 2.0 stdio server")
    _add_common_config_args(p_serve)
    p_serve.add_argument("--db", default=None, help="Path to brain_graph.db")
    p_serve.add_argument("--memories-md", default=None, help="Path to memories.md")
    p_serve.add_argument("--memories-db", default=None, help="Path to brain_memories.db")
    p_serve.add_argument("--debug", action="store_true", help="Log traces to stderr")

    # status
    p_status = sub.add_parser(
        "status",
        help="Show runtime diagnostics (Python/SQLite/FTS5), workspace paths, counts, staleness & Obsidian vault",
    )
    _add_common_config_args(p_status)
    p_status.add_argument("--db", default=None)
    p_status.add_argument("--memories-md", default=None)
    p_status.add_argument("--memories-db", default=None)
    p_status.add_argument("--format", choices=("md", "json"), default="md")
    p_status.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if runtime or workspace setup checks fail (doctor mode)",
    )

    # demo
    p_demo = sub.add_parser("demo", help="Build and query the bundled demo fixture in a temp dir")
    p_demo.add_argument("--query", default="atlas", help="Sample search query (default: atlas)")
    p_demo.add_argument("--format", choices=("md", "json"), default="md")

    # install
    p_install = sub.add_parser("install", help="Merge brain-graph stdio entry into an MCP client config")
    p_install.add_argument("--client", required=True, choices=VALID_CLIENTS)
    p_install.add_argument("--workspace", default=None, help="Workspace path to bind (default: CWD)")
    p_install.add_argument("--dry-run", action="store_true", help="Print merged JSON without writing")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return _cmd_init(args)
        if args.command == "build":
            return _cmd_build(args)
        if args.command == "query":
            return _cmd_query(args)
        if args.command == "memory":
            return _cmd_memory(args)
        if args.command == "serve":
            return _cmd_serve(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "demo":
            return _cmd_demo(args)
        if args.command == "install":
            return _cmd_install(args)
        parser.error(f"Unknown command: {args.command}")
        return 2
    except (
        FileExistsError,
        FileNotFoundError,
        ValueError,
        ReadOnlySQLError,
        QueryTimeoutError,
        FileAccessError,
        MemoryValidationError,
    ) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
