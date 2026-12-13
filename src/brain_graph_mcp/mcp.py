"""Zero-dependency Python 3 MCP stdio server for the workspace Graphify knowledge DB
and Obsidian-synced persistent memory store.

Wraps `BrainGraphDB` from `brain_graph_mcp.query` and `MemoryStore` from
`brain_graph_mcp.memory` over newline-delimited JSON-RPC 2.0 on stdin/stdout.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import sqlite3
import sys
import traceback
from pathlib import Path
from typing import Any

from .config import BrainGraphConfig, ENV_DB, resolve_config
from .memory import (
    MemoryStore,
    MemoryValidationError,
    VALID_CATEGORIES,
    format_memories_md,
)
from .query import (
    BrainGraphDB,
    ENV_DB_VAR,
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
    resolve_db_path,
    safe_json_dumps,
)

SERVER_NAME = "brain-graph"
SERVER_VERSION = "0.1.0"

SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
FALLBACK_PROTOCOL_VERSION = "2025-06-18"

MAX_RESPONSE_CHARS = 32_000

SERVER_INSTRUCTIONS = (
    "Use the brain_* tools to query the workspace owner's grounded workspace knowledge graph "
    "(profile, career history, workspace projects, AST & semantic code/doc nodes, rationales, "
    "hyperedges, cross-project links, and open risks/contradictions) "
    "and to maintain persistent Obsidian-synced memories in memories.md. "
    "Start with brain_about for high-level orientation, brain_search for hybrid BM25 search "
    "(facts, graph nodes, and saved memories), brain_project for project deep dives, "
    "brain_neighbors/brain_path for graph traversal, brain_read to inspect sandboxed workspace "
    "source/doc files (secrets blocked), brain_recent for timeline/language/status lookups, and "
    "brain_schema + brain_sql for custom read-only SQLite queries. "
    "Use brain_remember, brain_forget, and brain_memories to persist and manage durable user "
    "preferences, facts, architectural decisions, goals, and project notes across sessions "
    "(use memory_id/supersedes to update outdated entries; NEVER save secrets, API keys, "
    "passwords, tokens, or ephemeral scratch notes). "
    "Markdown views are also available via resources brain://about, brain://schema, "
    "brain://risks, and brain://memories."
)

# JSON-RPC 2.0 / MCP standard error codes
ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603
ERR_SERVER_NOT_INITIALIZED = -32002
ERR_RESOURCE_NOT_FOUND = -32002

READ_ONLY_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

WRITE_MEMORY_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}

DELETE_MEMORY_ANNOTATIONS: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}

MEMORY_CATEGORY_LIST = list(VALID_CATEGORIES)

TOOLS: list[dict[str, Any]] = [
    {
        "name": "brain_about",
        "description": (
            "Profile of the workspace owner, career history, top projects across the workspace, "
            "cross-project architectural hubs, open risks, saved memories, "
            "and DB staleness status."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_search",
        "description": (
            "Full-text FTS5 BM25 search across grounded profile facts, knowledge-graph nodes "
            "(code symbols, docs, concepts, papers, rationales), and saved persistent memories, "
            "enriched with top graph neighbors."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Search query string (keywords, concepts, symbols, camelCase/snake_case, or phrases).",
                },
                "project": {
                    "type": "string",
                    "description": "Optional project name filter (exact or fuzzy match).",
                },
                "file_type": {
                    "type": "string",
                    "description": (
                        "Optional filter on node file_type "
                        "(e.g. 'code', 'document', 'concept', 'paper', 'rationale', 'image')."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 15,
                    "description": "Maximum number of node hits to return (1-100, default: 15).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_project",
        "description": (
            "Deep dive on any workspace project by exact or fuzzy name: summary, tech stack, "
            "grounded facts, top god nodes, semantic concepts/rationales, top communities, "
            "hyperedges, cross-project links, and open risks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Project name (exact or fuzzy, e.g. 'atlas-api', 'nova-web').",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["name"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_neighbors",
        "description": (
            "BFS graph neighborhood (depth 1 or 2) around a node ID, project, symbol, file, or label, "
            "ranked by workspace relevance, cross-project edges, confidence, and degree."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Exact node ID, project name, label, filename, or search term to resolve as root node.",
                },
                "depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2,
                    "default": 1,
                    "description": "BFS traversal depth: 1 or 2 (default: 1).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 30,
                    "description": "Maximum number of neighbors to return (default: 30).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["target"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_path",
        "description": (
            "Shortest BFS path between two projects, concepts, files, or code symbols "
            "in the workspace knowledge graph."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Starting project name, node ID, or label.",
                },
                "target": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Destination project name, node ID, or label.",
                },
                "max_depth": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 15,
                    "default": 6,
                    "description": "Maximum number of hops to traverse (1-15, default: 6).",
                },
                "include_external": {
                    "type": "boolean",
                    "default": False,
                    "description": "Allow traversing through '(external)' third-party library nodes (default: false).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["source", "target"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_sql",
        "description": (
            "Run a strict read-only SQLite query (SELECT, WITH, or EXPLAIN only) against brain_graph.db "
            "opened in mode=ro with PRAGMA query_only=ON and a query execution timeout. Blocks writes, "
            "DDL, PRAGMAs, pragma_* table-valued functions, and stacked statements."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Single read-only SQL statement (SELECT, WITH, or EXPLAIN).",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "default": 100,
                    "description": "Maximum number of rows to return (default: 100).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_schema",
        "description": (
            "Compact reference of brain_graph.db tables, FTS5 full-text indexes, LLM-friendly views, "
            "and ready-to-use SQL recipes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_read",
        "description": (
            "Read a slice of a workspace source or documentation file safely (sandboxed to the "
            "workspace root with symlink resolution; blocks .env, private keys, credentials, "
            "databases, and binary files)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Workspace-relative (or workspace-contained) file path, e.g. from a node's source_file.",
                },
                "start_line": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000000,
                    "default": 1,
                    "description": "1-based starting line number (default: 1).",
                },
                "max_lines": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 300,
                    "default": 120,
                    "description": "Maximum number of lines to return (1-300, default: 120).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_recent",
        "description": (
            "List workspace projects ordered by last_modified descending, with optional filters "
            "for timeframe (since), programming language/stack, and project status, plus dated "
            "workspace nodes when 'since' is supplied."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {
                    "type": "string",
                    "description": "Optional date/month filter (e.g. '2026-11', '2026-11-15', or 'November 2026').",
                },
                "language": {
                    "type": "string",
                    "description": "Optional case-insensitive substring filter on primary_languages (e.g. 'Python', 'TypeScript').",
                },
                "status": {
                    "type": "string",
                    "description": "Optional project status filter (e.g. 'active', 'legacy_archive', 'superseded').",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 15,
                    "description": "Maximum number of projects to return (1-100, default: 15).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
    {
        "name": "brain_remember",
        "description": (
            "Save, update, or supersede a durable cross-session memory in Obsidian-synced "
            "brain/memories.md (with automatic FTS5 indexing). Use for durable user preferences, "
            "facts, decisions, goals, or project notes. Automatically blocks secrets and credentials."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 2000,
                    "description": "Concise, durable memory content (1-2000 chars; never include secrets or credentials).",
                },
                "category": {
                    "type": "string",
                    "enum": MEMORY_CATEGORY_LIST,
                    "default": "fact",
                    "description": "Memory category: preference, fact (default), decision, goal, or project_note.",
                },
                "subject": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Optional short label/subject (<= 120 chars).",
                },
                "project": {
                    "type": "string",
                    "description": "Optional workspace project name this memory relates to.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 12,
                    "description": "Optional list of short keyword tags (up to 12).",
                },
                "memory_id": {
                    "type": "string",
                    "description": "Optional existing memory ID to update in place.",
                },
                "supersedes": {
                    "type": "string",
                    "description": "Optional older memory ID to supersede/replace cleanly.",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        "annotations": WRITE_MEMORY_ANNOTATIONS,
    },
    {
        "name": "brain_forget",
        "description": (
            "Delete a persistent memory by ID from brain/memories.md and its shadow FTS5 index."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "memory_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Stable memory ID to remove (e.g. 'mem_20261204_a1b2c3').",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "required": ["memory_id"],
            "additionalProperties": False,
        },
        "annotations": DELETE_MEMORY_ANNOTATIONS,
    },
    {
        "name": "brain_memories",
        "description": (
            "List or FTS5-search persistent cross-session memories synced from Obsidian-editable "
            "brain/memories.md, optionally filtered by category or project."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Optional full-text search query across saved memories.",
                },
                "category": {
                    "type": "string",
                    "enum": MEMORY_CATEGORY_LIST,
                    "description": "Optional category filter: preference, fact, decision, goal, or project_note.",
                },
                "project": {
                    "type": "string",
                    "description": "Optional project name filter.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "default": 25,
                    "description": "Maximum number of memories to return (1-200, default: 25).",
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Output format: 'md' (Markdown, default) or 'json'.",
                },
            },
            "additionalProperties": False,
        },
        "annotations": READ_ONLY_ANNOTATIONS,
    },
]

TOOL_NAMES = frozenset(t["name"] for t in TOOLS)
TOOL_ALLOWED_ARGS: dict[str, frozenset[str]] = {
    t["name"]: frozenset(t["inputSchema"]["properties"].keys()) for t in TOOLS
}

RESOURCES: list[dict[str, Any]] = [
    {
        "uri": "brain://about",
        "name": "Workspace Owner — Profile & Project Catalog",
        "description": "Grounded profile, career history, workspace projects, cross-project hubs, open risks, and saved memories.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "brain://schema",
        "name": "Brain Graph SQLite Schema & Views Reference",
        "description": "Tables, FTS5 full-text indexes, LLM-friendly views, and high-value SQL recipes.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "brain://risks",
        "name": "Open Risks & Contradictions",
        "description": "Clean, deduplicated, target-project-grouped open risks and contradictions from v_open_risks_and_contradictions.",
        "mimeType": "text/markdown",
    },
    {
        "uri": "brain://memories",
        "name": "Saved Brain Memories (Obsidian-Synced)",
        "description": "Current persistent cross-session memories synced from brain/memories.md.",
        "mimeType": "text/markdown",
    },
]

RESOURCE_URIS = frozenset(r["uri"] for r in RESOURCES)


class _BadArgsError(ValueError):
    """Raised when tool arguments fail validation."""


def _log(msg: str, *, debug_only: bool = False, debug_enabled: bool = False) -> None:
    if debug_only and not debug_enabled:
        return
    sys.stderr.write(f"[brain-graph-mcp] {msg}\n")
    sys.stderr.flush()


def _sanitize_json_value(obj: Any) -> Any:
    """Recursively convert non-RFC-8259 values (NaN/Infinity, bytes, Path) to safe JSON types."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, (bytes, bytearray, memoryview)):
        raw = bytes(obj)
        hex_preview = raw[:16].hex() + ("..." if len(raw) > 16 else "")
        return f"<blob:{len(raw)} bytes:{hex_preview}>"
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, dict):
        return {str(k): _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return str(obj)


def _dump_json_pretty(data: Any) -> str:
    """Serialize data as strict RFC-8259 pretty JSON using query_brain_db.safe_json_dumps."""
    try:
        return safe_json_dumps(data, indent=2)
    except (TypeError, ValueError):
        return json.dumps(
            _sanitize_json_value(data),
            indent=2,
            ensure_ascii=False,
            allow_nan=False,
        )


def _dump_json_compact(data: Any) -> str:
    """Serialize data as strict RFC-8259 compact JSON (no whitespace indentation)."""
    return json.dumps(
        _sanitize_json_value(data),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def _compact_about_for_json(data: dict[str, Any]) -> str:
    """Keep brain_about(format='json') complete & parseable within MAX_RESPONSE_CHARS when possible."""
    pretty = _dump_json_pretty(data)
    if len(pretty) <= MAX_RESPONSE_CHARS:
        return pretty
    compact = _dump_json_compact(data)
    if len(compact) <= MAX_RESPONSE_CHARS:
        return compact

    # Trim verbose/redundant fields while preserving all top-level keys, projects, and security risks.
    slim: dict[str, Any] = dict(data)
    for section in ("identity", "career", "family_brand", "open_risks_and_contradictions"):
        rows = data.get(section)
        if isinstance(rows, list):
            trimmed_rows: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                item = {k: v for k, v in row.items() if k not in ("category", "node_id") and v is not None}
                if isinstance(item.get("fact"), str) and len(item["fact"]) > 220:
                    item["fact"] = item["fact"][:217] + "..."
                trimmed_rows.append(item)
            slim[section] = trimmed_rows
    projects = data.get("projects")
    if isinstance(projects, list):
        trimmed_projs: list[dict[str, Any]] = []
        for proj in projects:
            if not isinstance(proj, dict):
                continue
            item = dict(proj)
            if isinstance(item.get("summary"), str) and len(item["summary"]) > 180:
                item["summary"] = item["summary"][:177] + "..."
            trimmed_projs.append(item)
        slim["projects"] = trimmed_projs

    slim_pretty = _dump_json_pretty(slim)
    if len(slim_pretty) <= MAX_RESPONSE_CHARS:
        return slim_pretty
    return _dump_json_compact(slim)


def _cap_payload(
    text: str,
    *,
    is_json: bool = False,
    max_chars: int = MAX_RESPONSE_CHARS,
) -> str:
    """Enforce global response character ceiling without ever breaking JSON validity."""
    if len(text) <= max_chars:
        return text

    if not is_json:
        notice = f"\n\n[Truncated at {max_chars:,} chars — narrow your query or lower limit]"
        keep = max(0, max_chars - len(notice))
        cut = text[:keep]
        # Break cleanly on a newline near the boundary when possible.
        nl = cut.rfind("\n", max(0, keep - 240), keep)
        if nl > 0:
            cut = cut[:nl]
        return cut + notice

    hint = f"Truncated at {max_chars:,} chars — narrow your query or lower limit"
    original_chars = len(text)
    empty_envelope = _dump_json_pretty(
        {
            "truncated": True,
            "original_chars": original_chars,
            "hint": hint,
            "preview": "",
        }
    )
    preview_budget = max(0, max_chars - len(empty_envelope) - 32)
    preview = text[:preview_budget]

    while True:
        encoded = _dump_json_pretty(
            {
                "truncated": True,
                "original_chars": original_chars,
                "hint": hint,
                "preview": preview,
            }
        )
        if len(encoded) <= max_chars or not preview:
            return encoded
        overshoot = len(encoded) - max_chars
        shrink = max(overshoot, len(preview) // 10, 64)
        preview = preview[: max(0, len(preview) - shrink)]


def _tool_ok(text: str, *, is_json: bool = False) -> dict[str, Any]:
    capped = _cap_payload(text, is_json=is_json)
    return {"content": [{"type": "text", "text": capped}], "isError": False}


def _tool_err(message: str) -> dict[str, Any]:
    text = message if message.startswith("Error:") else f"Error: {message}"
    capped = _cap_payload(text, is_json=False)
    return {"content": [{"type": "text", "text": capped}], "isError": True}


def _is_valid_request_id(val: Any) -> bool:
    """MCP/JSON-RPC 2.0 request ID must be a string or integer (reject bool, None, float, list, dict)."""
    return isinstance(val, str) or (isinstance(val, int) and not isinstance(val, bool))


def _check_unknown_args(tool_name: str, args: dict[str, Any]) -> None:
    allowed = TOOL_ALLOWED_ARGS[tool_name]
    unknown = sorted(k for k in args.keys() if k not in allowed)
    if unknown:
        allowed_str = ", ".join(sorted(allowed)) or "(none)"
        raise _BadArgsError(
            f"Unknown argument(s) for {tool_name}: {', '.join(unknown)}. Allowed: {allowed_str}."
        )


def _req_str(args: dict[str, Any], key: str, *, max_len: int | None = None) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise _BadArgsError(f"Missing or invalid required string argument '{key}'.")
    cleaned = val.strip()
    if max_len is not None and len(cleaned) > max_len:
        raise _BadArgsError(f"Argument '{key}' exceeds maximum length of {max_len} characters.")
    return cleaned


def _opt_str(args: dict[str, Any], key: str, *, max_len: int | None = None) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise _BadArgsError(f"Argument '{key}' must be a string.")
    stripped = val.strip()
    if not stripped:
        return None
    if max_len is not None and len(stripped) > max_len:
        raise _BadArgsError(f"Argument '{key}' exceeds maximum length of {max_len} characters.")
    return stripped


def _opt_int(
    args: dict[str, Any],
    key: str,
    default: int,
    *,
    min_val: int,
    max_val: int,
) -> int:
    val = args.get(key)
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise _BadArgsError(f"Argument '{key}' must be an integer.")
    if val < min_val or val > max_val:
        raise _BadArgsError(f"Argument '{key}' must be between {min_val} and {max_val} (got {val}).")
    return val


def _opt_bool(args: dict[str, Any], key: str, default: bool) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise _BadArgsError(f"Argument '{key}' must be a boolean.")
    return val


def _opt_format(args: dict[str, Any]) -> str:
    val = args.get("format")
    if val is None:
        return "md"
    if not isinstance(val, str) or val not in ("md", "json"):
        raise _BadArgsError("Argument 'format' must be 'md' or 'json'.")
    return val


def _opt_category(args: dict[str, Any], key: str = "category", default: str | None = None) -> str | None:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, str) or val.strip() not in VALID_CATEGORIES:
        raise _BadArgsError(
            f"Argument '{key}' must be one of: {', '.join(VALID_CATEGORIES)}."
        )
    return val.strip()


def _opt_str_list(args: dict[str, Any], key: str, *, max_items: int = 12) -> list[str] | None:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, list):
        raise _BadArgsError(f"Argument '{key}' must be an array of strings.")
    if len(val) > max_items:
        raise _BadArgsError(f"Argument '{key}' supports at most {max_items} items.")
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            raise _BadArgsError(f"All items in '{key}' must be strings.")
        cleaned = item.strip()
        if cleaned:
            out.append(cleaned)
    return out


def _render_result(data: dict[str, Any], fmt: str, md_formatter: Any) -> tuple[str, bool]:
    if fmt == "json":
        return _dump_json_pretty(data), True
    return md_formatter(data), False


def _prepend_staleness_banner(md_text: str, staleness: dict[str, Any] | None) -> str:
    if not staleness or not staleness.get("stale"):
        return md_text
    # Avoid duplicating banner if format_about_md already rendered one.
    head = md_text[:600].lower()
    if "stale" in head and ("build_graph_db.py" in head or "brain-graph build" in head):
        return md_text
    reason = staleness.get("reason") or "graph.json is newer than brain_graph.db."
    banner = (
        f"> **Warning (Stale Graph DB):** {reason} "
        "Rebuild with `brain-graph build`.\n\n"
    )
    return banner + md_text


def _strip_subject_echo(subject: str, fact: str) -> str:
    subj = (subject or "").strip()
    body = (fact or "").strip()
    if not subj or not body:
        return body
    if body.lower() == subj.lower():
        return body
    for sep in (": ", " — ", " - ", " – "):
        prefix = subj + sep
        if body.lower().startswith(prefix.lower()):
            trimmed = body[len(prefix) :].strip()
            if trimmed:
                return trimmed
    return body


def _format_risks_md(rows: list[dict[str, Any]], db_path: Path) -> str:
    # Defensive deduplication by normalized (project, subject, fact)
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        proj = (row.get("project") or "(workspace)").strip()
        subj = (row.get("subject") or "").strip()
        fact = _strip_subject_echo(subj, row.get("fact") or "")
        key = (proj.lower(), subj.lower(), fact.lower())
        if key in seen:
            continue
        seen.add(key)
        item = dict(row)
        item["project"] = proj
        item["subject"] = subj
        item["fact"] = fact
        deduped.append(item)

    lines = [
        "# Open Risks & Contradictions",
        "",
        f"Source view: `v_open_risks_and_contradictions` in `{db_path}` · **{len(deduped)}** recorded item(s).",
        "",
    ]
    if not deduped:
        lines.append("_(no open risks or contradictions recorded)_")
        return "\n".join(lines) + "\n"

    grouped: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for row in deduped:
        grouped[row["project"]].append(row)

    for proj in sorted(grouped.keys(), key=lambda p: (p in ("(root)", "(workspace)"), p.lower())):
        items = grouped[proj]
        lines.append(f"## {proj} ({len(items)})")
        for item in items:
            src = f" _(source: `{item['source_file']}`)_" if item.get("source_file") else ""
            conf = f" [{item['confidence']}]" if item.get("confidence") else ""
            subj = item["subject"]
            fact = item["fact"]
            if subj and fact and fact.lower() != subj.lower():
                lines.append(f"- **{subj}**{conf}: {fact}{src}")
            else:
                lines.append(f"- **{subj or fact}**{conf}{src}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _format_remember_md(res: dict[str, Any]) -> str:
    action = res.get("action", "saved")
    mem = res.get("memory") or {}
    mem_id = mem.get("id", "")
    cat = mem.get("category", "fact")
    subj = mem.get("subject")
    proj = mem.get("project")
    tags = mem.get("tags") or []
    content = mem.get("content", "")
    superseded = res.get("superseded_id")

    lines = [f"# Memory {action.capitalize()}", ""]
    lines.append(f"- **ID:** `{mem_id}`")
    lines.append(f"- **Category:** `{cat}`")
    if subj:
        lines.append(f"- **Subject:** {subj}")
    if proj:
        lines.append(f"- **Project:** `{proj}`")
    if tags:
        lines.append(f"- **Tags:** {', '.join(f'`{t}`' for t in tags)}")
    if superseded:
        lines.append(f"- **Superseded:** `{superseded}`")
    lines.append(f"- **Content:** {content}")
    return "\n".join(lines) + "\n"


def _format_forget_md(res: dict[str, Any]) -> str:
    mem_id = res.get("memory_id", "")
    removed = res.get("removed") or {}
    lines = ["# Memory Forgotten", "", f"Removed memory `{mem_id}` from `brain/memories.md`."]
    if removed.get("content"):
        subj = f"**{removed['subject']}**: " if removed.get("subject") else ""
        lines.append(f"- Removed entry: {subj}{removed['content']}")
    return "\n".join(lines) + "\n"


class BrainMCPServer:
    """Stateless-connection MCP JSON-RPC 2.0 server over BrainGraphDB + MemoryStore."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        *,
        workspace: str | Path | None = None,
        memories_md: str | Path | None = None,
        memories_db: str | Path | None = None,
        config: BrainGraphConfig | None = None,
        debug: bool = False,
    ) -> None:
        self.config = config or resolve_config(
            workspace=workspace,
            db_path=db_path,
            memories_md=memories_md,
            memories_db=memories_db,
        )
        self.db_path = self.config.db_path if db_path is None else Path(db_path).expanduser().resolve()
        self.memories_md = self.config.memories_md if memories_md is None else Path(memories_md).expanduser().resolve()
        self.memories_db = self.config.memories_db if memories_db is None else Path(memories_db).expanduser().resolve()
        self.debug = debug
        self.initialized: bool = False
        self.protocol_version: str | None = None

    def _open_db(self) -> BrainGraphDB:
        # Open fresh read-only connection per request so atomic DB swaps by
        # `brain-graph build` are immediately visible without server restart.
        return BrainGraphDB(
            db_path=self.db_path,
            workspace_root=self.config.workspace,
            config=self.config,
        )

    def _open_memory_store(self) -> MemoryStore:
        return MemoryStore(
            md_path=self.memories_md,
            db_path=self.memories_db,
            config=self.config,
        )

    def _build_server_instructions(self) -> str:
        """Compute live project/graph/memory counts cleanly without hardcoded drift."""
        summary_parts: list[str] = []
        try:
            with self._open_db() as db:
                row = db.conn.execute(
                    "SELECT COUNT(*) FROM projects WHERE project NOT IN ('(root)', '(external)')"
                ).fetchone()
                proj_count = int(row[0]) if row else 0
                node_row = db.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()
                node_count = int(node_row[0]) if node_row else 0
                if proj_count > 0:
                    summary_parts.append(f"{proj_count} workspace projects, {node_count:,} graph nodes")
        except Exception:
            pass

        try:
            store = self._open_memory_store()
            stats = store.stats()
            mem_total = int(stats.get("total", 0))
            summary_parts.append(f"{mem_total} saved persistent memories in {self.memories_md.name}")
        except Exception:
            pass

        owner_possessive = (
            f"{self.config.owner.name}'s"
            if self.config.owner.name
            else "the workspace owner's"
        )
        live_ctx = f" ({'; '.join(summary_parts)})" if summary_parts else ""
        return (
            f"Use the brain_* tools to query {owner_possessive} grounded workspace knowledge graph"
            f"{live_ctx} and Obsidian-synced persistent memory store. "
            "Start with brain_about for profile/project orientation, brain_search for hybrid BM25 "
            "search across facts, graph nodes, and saved memories, brain_project for project deep dives, "
            "brain_neighbors/brain_path for graph traversal, brain_read to inspect workspace source/doc "
            "files (sandboxed; secrets blocked), brain_recent for timeline/language/status queries, and "
            "brain_schema + brain_sql for custom read-only SQLite queries. "
            "Use brain_remember, brain_forget, and brain_memories to store and manage durable user "
            "preferences, facts, architectural decisions, goals, and project notes across sessions "
            "(prefer updating via memory_id or supersedes; NEVER save secrets, API keys, passwords, "
            "tokens, or ephemeral scratch info). "
            "Markdown resources: brain://about, brain://schema, brain://risks, and brain://memories."
        )

    def _handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        client_version = params.get("protocolVersion")
        if isinstance(client_version, str) and client_version in SUPPORTED_PROTOCOL_VERSIONS:
            negotiated = client_version
        else:
            negotiated = FALLBACK_PROTOCOL_VERSION
        self.protocol_version = negotiated
        self.initialized = True
        return {
            "protocolVersion": negotiated,
            "capabilities": {
                "tools": {},
                "resources": {},
            },
            "serverInfo": {
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
            },
            "instructions": self._build_server_instructions(),
        }

    def _handle_tools_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _RPCError(ERR_INVALID_PARAMS, "Missing or invalid tool 'name'.")
        if name not in TOOL_NAMES:
            raise _RPCError(ERR_INVALID_PARAMS, f"Unknown tool: '{name}'.")

        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise _RPCError(ERR_INVALID_PARAMS, "Tool 'arguments' must be a JSON object.")

        try:
            _check_unknown_args(name, arguments)
            fmt = _opt_format(arguments)

            if name == "brain_about":
                with self._open_db() as db:
                    data = db.about()
                    staleness = data.get("staleness")
                    if not isinstance(staleness, dict):
                        staleness = db.check_staleness()
                        data["staleness"] = staleness
                if fmt == "json":
                    return _tool_ok(_compact_about_for_json(data), is_json=True)
                text = _prepend_staleness_banner(format_about_md(data), staleness)
                return _tool_ok(text, is_json=False)

            if name == "brain_search":
                query = _req_str(arguments, "query")
                project = _opt_str(arguments, "project")
                file_type = _opt_str(arguments, "file_type")
                limit = _opt_int(arguments, "limit", 15, min_val=1, max_val=100)
                with self._open_db() as db:
                    data = db.search(query, limit=limit, project=project, file_type=file_type)
                text, is_json = _render_result(data, fmt, format_search_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_project":
                proj_name = _req_str(arguments, "name")
                with self._open_db() as db:
                    data = db.project(proj_name)
                if not data.get("found"):
                    err_msg = data.get("error") or f"No project matching '{proj_name}' found."
                    if fmt == "json":
                        return _tool_err(f"{err_msg}\n{_dump_json_pretty(data)}")
                    avail = ", ".join(f"`{p}`" for p in data.get("available_projects", []))
                    suffix = f"\n\nAvailable projects: {avail}" if avail else ""
                    return _tool_err(f"{err_msg}{suffix}")
                text, is_json = _render_result(data, fmt, format_project_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_neighbors":
                target = _req_str(arguments, "target")
                depth = _opt_int(arguments, "depth", 1, min_val=1, max_val=2)
                limit = _opt_int(arguments, "limit", 30, min_val=1, max_val=200)
                with self._open_db() as db:
                    data = db.neighbors(target, depth=depth, limit=limit)
                if not data.get("found"):
                    err_msg = data.get("error") or f"No node matching '{target}' found."
                    if fmt == "json":
                        return _tool_err(f"{err_msg}\n{_dump_json_pretty(data)}")
                    return _tool_err(err_msg)
                text, is_json = _render_result(data, fmt, format_neighbors_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_path":
                source = _req_str(arguments, "source")
                target = _req_str(arguments, "target")
                max_depth = _opt_int(arguments, "max_depth", 6, min_val=1, max_val=15)
                include_external = _opt_bool(arguments, "include_external", False)
                with self._open_db() as db:
                    data = db.path(
                        source,
                        target,
                        max_depth=max_depth,
                        include_external=include_external,
                    )
                if not data.get("found") and data.get("error"):
                    err_msg = str(data["error"])
                    if fmt == "json":
                        return _tool_err(f"{err_msg}\n{_dump_json_pretty(data)}")
                    return _tool_err(err_msg)
                text, is_json = _render_result(data, fmt, format_path_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_sql":
                query = _req_str(arguments, "query")
                limit = _opt_int(arguments, "limit", 100, min_val=1, max_val=1000)
                with self._open_db() as db:
                    data = db.sql(query, limit=limit)
                text, is_json = _render_result(data, fmt, format_sql_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_schema":
                with self._open_db() as db:
                    data = db.schema()
                text, is_json = _render_result(data, fmt, format_schema_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_read":
                path = _req_str(arguments, "path")
                start_line = _opt_int(arguments, "start_line", 1, min_val=1, max_val=1_000_000)
                max_lines = _opt_int(arguments, "max_lines", 120, min_val=1, max_val=300)
                with self._open_db() as db:
                    data = db.read_file(path, start_line=start_line, max_lines=max_lines)
                text, is_json = _render_result(data, fmt, format_read_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_recent":
                since = _opt_str(arguments, "since")
                language = _opt_str(arguments, "language")
                status = _opt_str(arguments, "status")
                limit = _opt_int(arguments, "limit", 15, min_val=1, max_val=100)
                with self._open_db() as db:
                    data = db.recent(since=since, language=language, status=status, limit=limit)
                text, is_json = _render_result(data, fmt, format_recent_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_remember":
                content = _req_str(arguments, "content", max_len=2000)
                category = _opt_category(arguments, "category", default="fact") or "fact"
                subject = _opt_str(arguments, "subject", max_len=120)
                project = _opt_str(arguments, "project")
                tags = _opt_str_list(arguments, "tags", max_items=12)
                memory_id = _opt_str(arguments, "memory_id")
                supersedes = _opt_str(arguments, "supersedes")
                store = self._open_memory_store()
                data = store.remember(
                    content=content,
                    category=category,
                    subject=subject,
                    project=project,
                    tags=tags,
                    memory_id=memory_id,
                    supersedes=supersedes,
                )
                text, is_json = _render_result(data, fmt, _format_remember_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_forget":
                memory_id = _req_str(arguments, "memory_id")
                store = self._open_memory_store()
                data = store.forget(memory_id)
                text, is_json = _render_result(data, fmt, _format_forget_md)
                return _tool_ok(text, is_json=is_json)

            if name == "brain_memories":
                query = _opt_str(arguments, "query")
                category = _opt_category(arguments, "category", default=None)
                project = _opt_str(arguments, "project")
                limit = _opt_int(arguments, "limit", 25, min_val=1, max_val=200)
                store = self._open_memory_store()
                if query:
                    items = store.search(query, category=category, project=project, limit=limit)
                    title = f'Brain Memories matching "{query}"'
                else:
                    items = store.list_memories(category=category, project=project, limit=limit)
                    title = "Saved Brain Memories"
                if fmt == "json":
                    payload = {
                        "query": query,
                        "category": category,
                        "project": project,
                        "count": len(items),
                        "memories": items,
                        "stats": store.stats(),
                    }
                    return _tool_ok(_dump_json_pretty(payload), is_json=True)
                return _tool_ok(format_memories_md(items, title=title), is_json=False)

            raise _RPCError(ERR_INVALID_PARAMS, f"Unknown tool: '{name}'.")

        except (
            _BadArgsError,
            ReadOnlySQLError,
            QueryTimeoutError,
            FileAccessError,
            MemoryValidationError,
            ValueError,
            FileNotFoundError,
            sqlite3.Error,
        ) as exc:
            return _tool_err(f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # pragma: no cover - defensive guard
            _log(f"Unexpected error in tool '{name}': {traceback.format_exc()}")
            return _tool_err(f"Internal error executing '{name}': {exc}")

    def _handle_resources_read(self, params: dict[str, Any]) -> dict[str, Any]:
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            raise _RPCError(ERR_INVALID_PARAMS, "Missing or invalid resource 'uri'.")
        uri = uri.strip()

        if uri not in RESOURCE_URIS:
            raise _RPCError(
                ERR_RESOURCE_NOT_FOUND,
                f"Resource not found: {uri}",
                data={"uri": uri},
            )

        try:
            if uri == "brain://memories":
                store = self._open_memory_store()
                items = store.list_memories(limit=200)
                stats = store.stats()
                md = format_memories_md(items, title="Saved Brain Memories")
                header = f"_Source: `{stats.get('md_path', self.memories_md)}` · **{len(items)}** memory item(s)._\n\n"
                text = header + md
            else:
                with self._open_db() as db:
                    if uri == "brain://about":
                        data = db.about()
                        staleness = data.get("staleness")
                        if not isinstance(staleness, dict):
                            staleness = db.check_staleness()
                            data["staleness"] = staleness
                        text = _prepend_staleness_banner(format_about_md(data), staleness)
                    elif uri == "brain://schema":
                        text = format_schema_md(db.schema())
                    else:
                        rows = db.sql(
                            "SELECT id, category, subject, fact, project, source_file, node_id, confidence "
                            "FROM v_open_risks_and_contradictions ORDER BY project, id",
                            limit=500,
                        )["rows"]
                        text = _format_risks_md(rows, db.db_path)
        except (FileNotFoundError, sqlite3.Error, QueryTimeoutError, MemoryValidationError) as exc:
            raise _RPCError(ERR_INTERNAL, f"Error reading resource '{uri}': {exc}") from exc

        text = _cap_payload(text, is_json=False)
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": text,
                }
            ]
        }

    def handle_message(self, msg: Any) -> dict[str, Any] | None:
        """Process a single parsed JSON-RPC 2.0 message. Returns response dict or None for notifications."""
        if not isinstance(msg, dict):
            return _rpc_error(None, ERR_INVALID_REQUEST, "JSON-RPC message must be an object.")

        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and not _is_valid_request_id(req_id):
            return _rpc_error(
                None,
                ERR_INVALID_REQUEST,
                "Invalid JSON-RPC request 'id': must be a string or integer.",
            )

        if msg.get("jsonrpc") != "2.0":
            if not has_id:
                return None
            return _rpc_error(req_id, ERR_INVALID_REQUEST, "Only JSON-RPC 2.0 is supported.")

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            if not has_id:
                return None
            return _rpc_error(req_id, ERR_INVALID_REQUEST, "Missing or invalid 'method'.")

        # Notifications (no "id" field) must be handled silently with NO response.
        if not has_id:
            _log(f"notification: {method}", debug_only=True, debug_enabled=self.debug)
            return None

        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _rpc_error(req_id, ERR_INVALID_PARAMS, "'params' must be a JSON object.")

        _log(f"request id={req_id!r} method={method}", debug_only=True, debug_enabled=self.debug)

        try:
            if method == "initialize":
                result = self._handle_initialize(params)
            elif method == "ping":
                result = {}
            elif method in (
                "tools/list",
                "tools/call",
                "resources/list",
                "resources/templates/list",
                "resources/read",
            ):
                if not self.initialized:
                    raise _RPCError(
                        ERR_SERVER_NOT_INITIALIZED,
                        f"Server not initialized: call 'initialize' before '{method}'.",
                    )
                if method == "tools/list":
                    result = {"tools": TOOLS}
                elif method == "tools/call":
                    result = self._handle_tools_call(params)
                elif method == "resources/list":
                    result = {"resources": RESOURCES}
                elif method == "resources/templates/list":
                    result = {"resourceTemplates": []}
                else:
                    result = self._handle_resources_read(params)
            else:
                raise _RPCError(ERR_METHOD_NOT_FOUND, f"Method not found: '{method}'.")
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except _RPCError as exc:
            return _rpc_error(req_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # pragma: no cover - defensive guard
            _log(f"Unhandled exception for method '{method}': {traceback.format_exc()}")
            return _rpc_error(req_id, ERR_INTERNAL, f"Internal server error: {exc}")

    def handle_payload(self, payload: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Process a top-level parsed JSON payload (single message or JSON-RPC batch)."""
        if isinstance(payload, list):
            if self.protocol_version == "2025-06-18":
                return _rpc_error(
                    None,
                    ERR_INVALID_REQUEST,
                    "JSON-RPC batch requests are not supported in protocol version 2025-06-18.",
                )
            if not payload:
                return _rpc_error(None, ERR_INVALID_REQUEST, "Empty JSON-RPC batch.")
            responses = [
                resp for item in payload if (resp := self.handle_message(item)) is not None
            ]
            return responses if responses else None
        return self.handle_message(payload)

    def serve_stdio(self) -> int:
        """Main newline-delimited JSON-RPC stdio loop."""
        # Configure UTF-8 I/O streams if supported by the Python runtime.
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")

        resolved = resolve_db_path(self.db_path, config=self.config)
        _log(
            f"starting {SERVER_NAME} v{SERVER_VERSION} (db={resolved})",
            debug_only=True,
            debug_enabled=self.debug,
        )

        try:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError as exc:
                    _write_json(_rpc_error(None, ERR_PARSE, f"Parse error: {exc.msg}"))
                    continue

                resp = self.handle_payload(payload)
                if resp is not None:
                    _write_json(resp)
        except (BrokenPipeError, KeyboardInterrupt):
            return 0
        return 0


class _RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _write_json(payload: Any) -> None:
    """Emit strict RFC-8259 single-line newline-delimited JSON on stdout, flushed immediately."""
    line = json.dumps(
        _sanitize_json_value(payload),
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brain-graph serve",
        description="MCP JSON-RPC 2.0 stdio server for Graphify SQLite knowledge base & Obsidian memory store.",
    )
    parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace root directory (default: $BRAIN_GRAPH_WORKSPACE or CWD)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"Path to brain_graph.db (default: ${ENV_DB_VAR} or <workspace>/graphify-out/brain_graph.db)",
    )
    parser.add_argument(
        "--memories-md",
        default=None,
        help="Path to Obsidian memories markdown file (default: $BRAIN_MEMORIES_MD or <vault>/memories.md)",
    )
    parser.add_argument(
        "--memories-db",
        default=None,
        help="Path to shadow memories FTS5 SQLite DB (default: $BRAIN_MEMORIES_DB or <workspace>/graphify-out/brain_memories.db)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Log request/notification traces to stderr.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    server = BrainMCPServer(
        db_path=args.db,
        workspace=args.workspace,
        memories_md=args.memories_md,
        memories_db=args.memories_db,
        debug=args.debug,
    )
    return server.serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
