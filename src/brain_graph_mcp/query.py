"""Read-only query CLI and Python library for the workspace Graphify knowledge DB."""
from __future__ import annotations

import argparse
import collections
import fnmatch
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import BrainGraphConfig, ENV_DB, resolve_config

DEFAULT_QUERY_TIMEOUT_SEC = 2.0
ENV_DB_VAR = ENV_DB

FORBIDDEN_SQL_KEYWORDS = frozenset({
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "ALTER",
    "CREATE",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "REINDEX",
    "REPLACE",
    "PRAGMA",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "RELEASE",
    "ANALYZE",
    "TRIGGER",
    "UPSERT",
})

ALLOWED_SQL_STARTERS = frozenset({"SELECT", "WITH", "EXPLAIN"})

SCHEMA_RECIPES: list[dict[str, str]] = [
    {
        "name": "Personal & career profile",
        "description": "Grounded identity, career history, family/brand ecosystem, and project facts.",
        "sql": "SELECT category, subject, fact, project, source_file FROM v_about_me ORDER BY category, id LIMIT 40",
    },
    {
        "name": "Project landscape by size & coupling",
        "description": "All workspace projects (excluding external libraries) ranked by node count.",
        "sql": "SELECT project, category, status, node_count, ast_nodes, semantic_nodes, cross_project_edges, primary_languages FROM v_project_summary",
    },
    {
        "name": "Top god nodes (architectural hubs)",
        "description": "Highest-degree nodes across the entire knowledge graph.",
        "sql": "SELECT * FROM v_god_nodes LIMIT 20",
    },
    {
        "name": "Cross-project links",
        "description": "Edges bridging two distinct workspace projects (excluding external libs).",
        "sql": "SELECT * FROM v_cross_project_links LIMIT 30",
    },
    {
        "name": "Open risks & contradictions",
        "description": "Documented divergences, security issues, and unresolved contradictions.",
        "sql": "SELECT subject, fact, project, source_file, confidence FROM v_open_risks_and_contradictions ORDER BY project, id",
    },
    {
        "name": "FTS5 semantic node search (BM25)",
        "description": "Full-text BM25 search across labels, rationales, paths, and communities.",
        "sql": (
            "SELECT n.id, n.label, n.project, n.file_type, n.degree, n.source_file, "
            "substr(COALESCE(n.rationale, ''), 1, 180) AS rationale_preview "
            "FROM nodes_fts f JOIN nodes n ON n.id = f.id "
            "WHERE nodes_fts MATCH '\"atlas\" OR \"theme\"' "
            "ORDER BY bm25(nodes_fts) ASC LIMIT 15"
        ),
    },
]

_PROJECT_STATUS_RANK: dict[str, int] = {
    "active": 0,
    "export_artifact": 1,
    "superseded": 2,
    "legacy_archive": 3,
    "placeholder_superseded": 4,
    "virtual": 5,
}

_BOILERPLATE_CONFIG_FILENAMES = frozenset({
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "jsconfig.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "cargo.lock",
})

_GENERIC_JS_GLOBAL_SYMBOLS = frozenset({
    "DATE",
    "ERROR",
    "MAP",
    "SET",
    "ARRAY",
    "OBJECT",
    "STRING",
    "NUMBER",
    "BOOLEAN",
    "PROMISE",
    "JSON",
    "MATH",
    "WINDOW",
    "DOCUMENT",
    "CONSOLE",
    "URL",
    "EVENT",
    "NODE",
    "PATH",
})

_SENSITIVE_EXTENSIONS = frozenset({
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
})

_SENSITIVE_EXACT_NAMES = frozenset({
    ".env",
    "token.json",
    ".npmrc",
    ".netrc",
    ".pypirc",
})

_SENSITIVE_PREFIXES = (
    ".env.",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
)

_SENSITIVE_REL_PATHS: frozenset[str] = frozenset()

_MONTH_NAMES: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_EXT_LANG_MAP: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".md": "markdown",
    ".rs": "rust",
    ".sql": "sql",
    ".json": "json",
    ".dart": "dart",
    ".swift": "swift",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".sh": "bash",
    ".html": "html",
    ".css": "css",
    ".astro": "astro",
}

_CAMEL_SPLIT_1 = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_CAMEL_SPLIT_2 = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")
_POSSESSIVE_RE = re.compile(r"(?<=[^\W_])['’]s\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_SECURITY_RISK_RE = re.compile(
    r"\b(security|rls|escalat|credential|plaintext|api\s*key|secret|auth|password|token|"
    r"role|privilege|injection|leak|unauthenticated|bypass|exposure|vuln|csrf|xss)\b",
    re.IGNORECASE,
)


class ReadOnlySQLError(ValueError):
    """Raised when a SQL query violates strict read-only rules."""


class QueryTimeoutError(Exception):
    """Raised when a SQLite query exceeds its configured execution timeout."""


class FileAccessError(ValueError):
    """Raised when a file read violates workspace sandbox or sensitive-file rules."""


def _sanitize_json_value(obj: Any) -> Any:
    """Recursively sanitize values for strict RFC-8259 JSON serialization."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, (bytes, bytearray, memoryview)):
        raw = bytes(obj)
        preview = raw[:16].hex()
        if len(raw) > 16:
            preview += "..."
        return f"<blob:{len(raw)} bytes:{preview}>"
    if isinstance(obj, dict):
        return {str(k): _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return [_sanitize_json_value(v) for v in sorted(obj, key=str)]
    if isinstance(obj, Path):
        return str(obj)
    return str(obj)


def safe_json_dumps(
    obj: Any,
    indent: int | None = 2,
    ensure_ascii: bool = False,
    **kwargs: Any,
) -> str:
    """Serialize obj as strict RFC-8259 JSON (no NaN/Infinity, BLOB-safe)."""
    kwargs.pop("allow_nan", None)
    sanitized = _sanitize_json_value(obj)
    return json.dumps(
        sanitized,
        indent=indent,
        ensure_ascii=ensure_ascii,
        allow_nan=False,
        **kwargs,
    )


def resolve_db_path(
    db_path: str | Path | None = None,
    config: BrainGraphConfig | None = None,
) -> Path:
    """Resolve DB path from explicit arg -> config/env -> workspace default."""
    if db_path:
        return Path(db_path).expanduser().resolve()
    if config is not None:
        return config.db_path
    return resolve_config().db_path


class _TimeoutCursor(sqlite3.Cursor):
    """Cursor wrapper that converts SQLite progress-handler interrupts to QueryTimeoutError."""

    def _run_checked(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            conn = self.connection
            if getattr(conn, "_timed_out", False) or "interrupted" in str(exc).lower():
                t = getattr(conn, "_query_timeout_sec", DEFAULT_QUERY_TIMEOUT_SEC)
                raise QueryTimeoutError(
                    f"SQL query exceeded timeout of {t:.2f}s and was aborted."
                ) from exc
            raise

    def execute(self, sql: str, parameters: Any = ()) -> "_TimeoutCursor":
        arm = getattr(self.connection, "_arm_deadline", None)
        if callable(arm):
            arm()
        return self._run_checked(super().execute, sql, parameters)

    def fetchone(self) -> Any:
        return self._run_checked(super().fetchone)

    def fetchmany(self, size: int | None = None) -> list[Any]:
        if size is None:
            return self._run_checked(super().fetchmany)
        return self._run_checked(super().fetchmany, size)

    def fetchall(self) -> list[Any]:
        return self._run_checked(super().fetchall)

    def __next__(self) -> Any:
        return self._run_checked(super().__next__)


class _ReadOnlyTimeoutConnection(sqlite3.Connection):
    """Read-only SQLite connection with per-query deadline enforcement."""

    _query_timeout_sec: float = DEFAULT_QUERY_TIMEOUT_SEC
    _deadline: float | None = None
    _timed_out: bool = False

    def _configure_timeout(self, timeout_sec: float) -> None:
        self._query_timeout_sec = float(timeout_sec)
        self._deadline = time.monotonic() + self._query_timeout_sec
        self._timed_out = False

        def _progress_handler() -> int:
            if self._deadline is not None and time.monotonic() > self._deadline:
                self._timed_out = True
                return 1
            return 0

        self.set_progress_handler(_progress_handler, 10000)

    def _arm_deadline(self, timeout_sec: float | None = None) -> None:
        t = self._query_timeout_sec if timeout_sec is None else float(timeout_sec)
        self._deadline = time.monotonic() + t
        self._timed_out = False

    def cursor(self, factory: Any = _TimeoutCursor) -> _TimeoutCursor:
        return super().cursor(factory)

    def execute(self, sql: str, parameters: Any = ()) -> _TimeoutCursor:
        cur = self.cursor()
        return cur.execute(sql, parameters)


def open_readonly_connection(
    db_path: str | Path | None = None,
    timeout_sec: float = DEFAULT_QUERY_TIMEOUT_SEC,
) -> sqlite3.Connection:
    """Open SQLite strictly read-only via URI mode=ro, busy_timeout, query_only, and progress timeout."""
    if timeout_sec <= 0:
        raise ValueError("timeout_sec must be > 0")
    resolved = resolve_db_path(db_path)
    if not resolved.exists():
        raise FileNotFoundError(
            f"Brain graph database not found at: {resolved}\n"
            "Build it first with: brain-graph build"
        )
    encoded_path = urllib.parse.quote(resolved.as_posix(), safe="/:")
    uri = f"file:{encoded_path}?mode=ro"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=10.0,
        factory=_ReadOnlyTimeoutConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 2000")
    conn.execute("PRAGMA query_only = ON")
    conn._configure_timeout(timeout_sec)
    return conn


def _normalize_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (text or "").lower())


def _escape_like(text: str) -> str:
    """Escape LIKE wildcard characters (\\, %, _) for use with ESCAPE '\\'."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _split_camel_parts(token: str) -> list[str]:
    """Split a single camelCase/PascalCase token into component parts."""
    if not token:
        return []
    s = _CAMEL_SPLIT_1.sub(" ", token)
    s = _CAMEL_SPLIT_2.sub(" ", s)
    parts = [p for p in s.split(" ") if p]
    return parts if parts else [token]


def expand_identifier_tokens(text: str) -> str:
    """Expand camelCase and snake_case identifiers into space-separated searchable tokens."""
    if not text:
        return ""
    cleaned = _POSSESSIVE_RE.sub("", text)
    raw_words = re.findall(r"[^\W_]+", cleaned, flags=re.UNICODE)
    out: list[str] = []
    seen: set[str] = set()
    for w in raw_words:
        wl = w.lower()
        if wl not in seen:
            out.append(w)
            seen.add(wl)
        parts = _split_camel_parts(w)
        if len(parts) > 1:
            for p in parts:
                pl = p.lower()
                if pl not in seen:
                    out.append(p)
                    seen.add(pl)
    return " ".join(out)


def sanitize_fts_tokens(raw_query: str) -> list[str]:
    """Extract Unicode-aware, possessive-stripped, camelCase/snake_case-split tokens for FTS5."""
    if not raw_query:
        return []
    cleaned = _POSSESSIVE_RE.sub("", raw_query)
    raw_words = re.findall(r"[^\W_]+", cleaned, flags=re.UNICODE)
    tokens: list[str] = []
    for word in raw_words:
        parts = _split_camel_parts(word)
        tokens.extend(parts)
    return tokens


def _extract_raw_query_words(raw_query: str) -> list[str]:
    if not raw_query:
        return []
    cleaned = _POSSESSIVE_RE.sub("", raw_query)
    return re.findall(r"[^\W_]+", cleaned, flags=re.UNICODE)


def build_fts_match(tokens: list[str], mode: str = "AND") -> str:
    """Build a syntax-safe FTS5 MATCH expression by double-quoting every token."""
    cleaned = [t.replace('"', "") for t in tokens if t]
    if not cleaned:
        return ""
    quoted = [f'"{t}"' for t in cleaned]
    mode_u = mode.upper()
    if mode_u == "OR":
        return " OR ".join(quoted)
    if mode_u == "PREFIX_OR":
        return " OR ".join(f'"{t}"*' for t in cleaned)
    return " AND ".join(quoted)


def _build_smart_fts_match(raw_query: str, mode: str = "AND") -> str:
    """Build a syntax-safe FTS5 MATCH query that matches BOTH raw camelCase identifiers and split tokens.

    Example: 'ThemeColors' -> '("ThemeColors" OR ("Theme" AND "Colors"))'
    so both `project='NovaWeb'` and `label_tokens='theme colors'` match reliably.
    """
    raw_words = _extract_raw_query_words(raw_query)
    if not raw_words:
        return ""
    mode_u = mode.upper()
    groups: list[str] = []
    for word in raw_words:
        w = word.replace('"', "")
        if not w:
            continue
        parts = [p.replace('"', "") for p in _split_camel_parts(w) if p.replace('"', "")]
        if mode_u == "PREFIX_OR":
            if len(parts) > 1:
                inner = " AND ".join(f'"{p}"*' for p in parts)
                groups.append(f'("{w}"* OR ({inner}))')
            else:
                groups.append(f'"{w}"*')
        elif mode_u == "OR":
            if len(parts) > 1:
                inner = " OR ".join(f'"{p}"' for p in parts)
                groups.append(f'("{w}" OR {inner})')
            else:
                groups.append(f'"{w}"')
        else:  # AND
            if len(parts) > 1:
                inner = " AND ".join(f'"{p}"' for p in parts)
                groups.append(f'("{w}" OR ({inner}))')
            else:
                groups.append(f'"{w}"')
    if not groups:
        return ""
    joiner = " OR " if mode_u in ("OR", "PREFIX_OR") else " AND "
    return joiner.join(groups)


def _strip_sql_comments_and_strings(sql: str) -> tuple[str, list[str], bool]:
    """Scan SQL, stripping comments & replacing quoted literals/identifiers with placeholders.

    Returns (sanitized_sql, quoted_identifiers, has_unterminated_literal_or_comment).
    """
    out: list[str] = []
    quoted_idents: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        # Line comment --
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        # Block comment /* ... */
        if ch == "/" and nxt == "*":
            i += 2
            closed = False
            while i + 1 < n:
                if sql[i] == "*" and sql[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                i += 1
            if not closed:
                return "", [], True
            out.append(" ")
            continue
        # Single-quoted string literal
        if ch == "'":
            i += 1
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                return "", [], True
            out.append(" '' ")
            continue
        # Double-quoted identifier
        if ch == '"':
            i += 1
            ident_chars: list[str] = []
            closed = False
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        ident_chars.append('"')
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                ident_chars.append(sql[i])
                i += 1
            if not closed:
                return "", [], True
            quoted_idents.append("".join(ident_chars))
            out.append(' "" ')
            continue
        # Backtick identifier
        if ch == "`":
            i += 1
            ident_chars = []
            closed = False
            while i < n:
                if sql[i] == "`":
                    if i + 1 < n and sql[i + 1] == "`":
                        ident_chars.append("`")
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                ident_chars.append(sql[i])
                i += 1
            if not closed:
                return "", [], True
            quoted_idents.append("".join(ident_chars))
            out.append(" `` ")
            continue
        # Bracket identifier [...]
        if ch == "[":
            i += 1
            ident_chars = []
            closed = False
            while i < n:
                if sql[i] == "]":
                    i += 1
                    closed = True
                    break
                ident_chars.append(sql[i])
                i += 1
            if not closed:
                return "", [], True
            quoted_idents.append("".join(ident_chars))
            out.append(" [] ")
            continue
        out.append(ch)
        i += 1
    return "".join(out), quoted_idents, False


def validate_readonly_sql(query: str) -> str:
    """Validate that a SQL query is a single strictly read-only SELECT/WITH/EXPLAIN."""
    if not query or not query.strip():
        raise ReadOnlySQLError("SQL query is empty.")
    stripped = query.strip()

    sanitized, quoted_idents, unterminated = _strip_sql_comments_and_strings(stripped)
    if unterminated:
        raise ReadOnlySQLError("SQL query contains an unterminated string literal or comment.")

    # Strip at most one trailing semicolon AFTER stripping comments (allows `SELECT 1; -- comment`)
    sanitized_trimmed = sanitized.rstrip()
    if sanitized_trimmed.endswith(";"):
        sanitized_trimmed = sanitized_trimmed[:-1].rstrip()
    if ";" in sanitized_trimmed:
        raise ReadOnlySQLError("Multi-statement SQL (';') is not allowed.")

    # Block quoted pragma_* table-valued functions (e.g. "pragma_database_list", [pragma_integrity_check])
    for ident in quoted_idents:
        if ident.strip().lower().startswith("pragma_"):
            raise ReadOnlySQLError(f"Forbidden PRAGMA table-valued function detected: {ident}")

    # Tokenize into identifier words and structural punctuation so we can inspect context
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[(),.;]", sanitized_trimmed)
    words = [t for t in tokens if re.match(r"^[A-Za-z_]", t)]
    if not words:
        raise ReadOnlySQLError("SQL query contains no executable statement.")

    first = words[0].upper()
    if first not in ALLOWED_SQL_STARTERS:
        raise ReadOnlySQLError(
            f"Only SELECT, WITH, or EXPLAIN queries are permitted (got '{first}')."
        )

    for idx, tok in enumerate(tokens):
        if not re.match(r"^[A-Za-z_]", tok):
            continue
        tu = tok.upper()
        prev_tok = tokens[idx - 1].upper() if idx > 0 else ""
        next_tok = tokens[idx + 1].upper() if idx + 1 < len(tokens) else ""

        # Block pragma_* table-valued functions unconditionally
        if tu.startswith("PRAGMA_"):
            raise ReadOnlySQLError(f"Forbidden PRAGMA table-valued function detected: {tok}")

        if tu in FORBIDDEN_SQL_KEYWORDS:
            # Allow SQLite scalar REPLACE(x, y, z) function calls (never REPLACE INTO / OR REPLACE)
            if tu == "REPLACE" and next_tok == "(" and prev_tok not in ("", "OR", "CONFLICT"):
                continue
            # Allow benign column/table aliases immediately after AS (e.g. `AS release`, `AS trigger`)
            if prev_tok == "AS":
                continue
            raise ReadOnlySQLError(f"Forbidden write/admin SQL keyword detected: {tu}")

    return stripped


def _disambiguate_columns(raw_columns: list[str]) -> list[str]:
    """Deterministically disambiguate duplicate SQL column names (id, id_2, id_3, ...)."""
    seen_counts: dict[str, int] = {}
    used: set[str] = set()
    result: list[str] = []
    for col in raw_columns:
        base = col if col else "col"
        if base not in used:
            used.add(base)
            seen_counts[base] = 1
            result.append(base)
        else:
            n = seen_counts.get(base, 1) + 1
            while f"{base}_{n}" in used:
                n += 1
            cand = f"{base}_{n}"
            seen_counts[base] = n
            used.add(cand)
            result.append(cand)
    return result


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _is_config_source(source_file: str | None) -> bool:
    if not source_file:
        return False
    base = Path(source_file).name.lower()
    return base in _BOILERPLATE_CONFIG_FILENAMES


def _strip_subject_echo(subject: str, fact: str) -> str:
    """Remove redundant leading subject repetition from a fact string for clean display."""
    s = (subject or "").strip()
    f = (fact or "").strip()
    if not s or not f:
        return f
    fl = f.lower()
    sl = s.lower()
    if fl == sl:
        return ""
    if fl.startswith(sl):
        rest = f[len(s):]
        # Only strip if followed by punctuation/whitespace separator (avoid chopping a longer word)
        if rest and rest[0] in (" ", ":", "-", "—", "–", ",", ";", "|", "("):
            cleaned = rest.lstrip(" :-—–,;|")
            if cleaned:
                return cleaned
    return f


def _risk_priority_key(risk: dict[str, Any]) -> tuple[int, str, int]:
    """Sort security/credential risks first, then architecture/sync contradictions, then rest."""
    blob = f"{risk.get('subject') or ''} {risk.get('fact') or ''}"
    if _SECURITY_RISK_RE.search(blob):
        tier = 0
    elif re.search(r"\b(contradict|diverg|mismatch|stale|missing|broken|offline|sync|bug|race)\b", blob, re.I):
        tier = 1
    else:
        tier = 2
    return (tier, (risk.get("project") or "").lower(), int(risk.get("id") or 0))


def _parse_since_date(since: str) -> tuple[str, str | None]:
    """Parse flexible 'since' string into (iso_date 'YYYY-MM-DD', exact_month 'YYYY-MM' | None)."""
    raw = since.strip()
    if not raw:
        raise ValueError("Empty 'since' value.")

    # YYYY-MM-DD
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", raw)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        datetime(y, mo, d)  # validates calendar date
        return f"{y:04d}-{mo:02d}-{d:02d}", None

    # YYYY-MM
    m = re.fullmatch(r"(\d{4})-(\d{2})", raw)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        datetime(y, mo, 1)
        return f"{y:04d}-{mo:02d}-01", f"{y:04d}-{mo:02d}"

    # YYYY
    m = re.fullmatch(r"(\d{4})", raw)
    if m:
        y = int(m.group(1))
        return f"{y:04d}-01-01", None

    # Relative shorthand: 7d, 30d, 90d
    m = re.fullmatch(r"(\d+)\s*d", raw, flags=re.IGNORECASE)
    if m:
        days = int(m.group(1))
        dt = datetime.now(timezone.utc) - timedelta(days=days)
        return dt.strftime("%Y-%m-%d"), None

    # Natural "Month YYYY" or "YYYY Month" (e.g., "November 2026", "Nov 2026")
    parts = re.findall(r"[A-Za-z]+|\d{4}", raw)
    if len(parts) == 2:
        a, b = parts
        if a.isalpha() and b.isdigit() and a.lower() in _MONTH_NAMES:
            mo = _MONTH_NAMES[a.lower()]
            y = int(b)
            return f"{y:04d}-{mo:02d}-01", f"{y:04d}-{mo:02d}"
        if b.isalpha() and a.isdigit() and b.lower() in _MONTH_NAMES:
            mo = _MONTH_NAMES[b.lower()]
            y = int(a)
            return f"{y:04d}-{mo:02d}-01", f"{y:04d}-{mo:02d}"

    raise ValueError(
        f"Unsupported 'since' date format: {since!r}. "
        "Use YYYY-MM-DD, YYYY-MM, 'Month YYYY' (e.g. 'November 2026'), or '<N>d'."
    )


def _is_sensitive_path(
    raw_path: str,
    rel_path: str,
    extra_blocklist: tuple[str, ...] = (),
) -> str | None:
    """Return a denial reason if raw_path or rel_path matches sensitive file blocklist."""
    rel_norm = rel_path.replace("\\", "/").strip("/")
    rel_lower = rel_norm.lower()
    if rel_lower in _SENSITIVE_REL_PATHS:
        return f"Access denied: '{rel_norm}' is on the sensitive credentials blocklist."

    for pat in extra_blocklist:
        p_norm = pat.strip().replace("\\", "/").strip("/")
        if not p_norm:
            continue
        if fnmatch.fnmatch(rel_lower, p_norm.lower()) or fnmatch.fnmatch(Path(rel_lower).name, p_norm.lower()):
            return f"Access denied: '{rel_norm}' matches configured read_blocklist ('{pat}')."

    # Inspect every path component in both requested and resolved paths
    for candidate_str in (raw_path.replace("\\", "/"), rel_norm):
        parts = [p for p in candidate_str.split("/") if p and p not in (".", "..")]
        for part in parts:
            pl = part.lower()
            if "secret" in pl or "credential" in pl:
                return f"Access denied: path contains sensitive pattern ('{part}')."
        if parts:
            base = parts[-1].lower()
            if base in _SENSITIVE_EXACT_NAMES:
                return f"Access denied: sensitive file '{parts[-1]}' cannot be read."
            for pref in _SENSITIVE_PREFIXES:
                if base.startswith(pref):
                    return f"Access denied: sensitive file '{parts[-1]}' cannot be read."
            if ".sqlite" in base:
                return f"Access denied: database file '{parts[-1]}' cannot be read."
            for ext in _SENSITIVE_EXTENSIONS:
                if base.endswith(ext):
                    return f"Access denied: sensitive/database file '{parts[-1]}' cannot be read."
    return None


class BrainGraphDB:
    """Read-only interface to brain_graph.db."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        timeout_sec: float = DEFAULT_QUERY_TIMEOUT_SEC,
        memory_store: Any | None = None,
        *,
        workspace_root: str | Path | None = None,
        config: BrainGraphConfig | None = None,
    ) -> None:
        self.config = config or resolve_config(workspace=workspace_root, db_path=db_path)
        self.db_path = resolve_db_path(db_path, config=self.config)
        self.timeout_sec = float(timeout_sec)
        self.conn = open_readonly_connection(self.db_path, timeout_sec=self.timeout_sec)
        self._memory_store = memory_store
        self._explicit_workspace_root = (
            Path(workspace_root).expanduser().resolve() if workspace_root is not None else None
        )
        self._nodes_fts_cols: list[str] | None = None
        self._facts_fts_cols: list[str] | None = None

    def close(self) -> None:
        if self.conn:
            self.conn.close()

    def __enter__(self) -> "BrainGraphDB":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cur = self.conn.execute(sql, params)
        return [_row_to_dict(r) for r in cur.fetchall()]

    def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        cur = self.conn.execute(sql, params)
        row = cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    def _meta_dict(self) -> dict[str, str]:
        rows = self._fetchall("SELECT key, value FROM meta")
        return {r["key"]: r["value"] for r in rows}

    def _workspace_root(self) -> Path:
        if self._explicit_workspace_root is not None:
            return self._explicit_workspace_root
        meta = self._meta_dict()
        root_str = meta.get("root_path", "").strip()
        if root_str:
            return Path(root_str).expanduser().resolve()
        return self.config.workspace.resolve()

    def _get_nodes_fts_bm25_expr(self) -> str:
        """Build column-weighted bm25(nodes_fts, ...) gracefully supporting 8-col and 7-col schemas."""
        if self._nodes_fts_cols is None:
            cols = [r["name"] for r in self._fetchall("PRAGMA table_info(nodes_fts)")]
            self._nodes_fts_cols = cols
        cols = self._nodes_fts_cols
        weight_map = {
            "id": 0.0,
            "label": 10.0,
            "label_tokens": 8.0,
            "project": 1.5,
            "file_type": 0.5,
            "source_file": 1.0,
            "rationale": 5.0,
            "community_label": 2.5,
        }
        if cols and all(c in weight_map for c in cols):
            weights = ", ".join(str(weight_map[c]) for c in cols)
            return f"bm25(nodes_fts, {weights})"
        return "bm25(nodes_fts)"

    def _get_facts_fts_bm25_expr(self) -> str:
        """Build column-weighted bm25(facts_fts, ...) supporting both 6-col and 5-col schemas."""
        if self._facts_fts_cols is None:
            cols = [r["name"] for r in self._fetchall("PRAGMA table_info(facts_fts)")]
            self._facts_fts_cols = cols
        cols = self._facts_fts_cols
        weight_map = {
            "fact_id": 0.0,
            "category": 1.0,
            "subject": 5.0,
            "fact": 3.0,
            "fact_tokens": 2.5,
            "project": 1.5,
        }
        if cols and all(c in weight_map for c in cols):
            weights = ", ".join(str(weight_map[c]) for c in cols)
            return f"bm25(facts_fts, {weights})"
        return "bm25(facts_fts)"

    def _get_memory_store(self) -> Any | None:
        if self._memory_store is not None:
            return self._memory_store
        try:
            tools_dir = Path(__file__).resolve().parent
            if str(tools_dir) not in sys.path:
                sys.path.insert(0, str(tools_dir))
            import memory_store as _ms  # type: ignore[import-not-found]

            env_md = os.environ.get("BRAIN_MEMORIES_MD", "").strip()
            md_path = Path(env_md).expanduser() if env_md else _ms.DEFAULT_MEMORIES_MD
            if not md_path.exists():
                return None
            return _ms.MemoryStore()
        except Exception:
            return None

    def _top_neighbors_for_node(self, node_id: str, limit: int = 3) -> list[dict[str, Any]]:
        sql = """
            SELECT
                e.relation,
                e.confidence,
                e.source_file,
                CASE
                    WHEN e.source_project != e.target_project
                     AND e.source_project != '(external)'
                     AND e.target_project != '(external)'
                    THEN 1 ELSE 0
                END AS is_cross_project,
                CASE WHEN e.source_id = ? THEN '->' ELSE '<-' END AS direction,
                n.id AS neighbor_id,
                n.label AS neighbor_label,
                n.project AS neighbor_project,
                n.degree AS neighbor_degree
            FROM edges e
            JOIN nodes n ON n.id = CASE WHEN e.source_id = ? THEN e.target_id ELSE e.source_id END
            WHERE e.source_id = ? OR e.target_id = ?
            ORDER BY
                CASE WHEN n.project = '(external)' THEN 1 ELSE 0 END ASC,
                is_cross_project DESC,
                COALESCE(e.confidence_score, 0.5) DESC,
                n.degree DESC
            LIMIT ?
        """
        return self._fetchall(sql, (node_id, node_id, node_id, node_id, limit))

    @staticmethod
    def _project_sort_key(p: dict[str, Any], ql: str) -> tuple[int, int, int, str]:
        status_rank = _PROJECT_STATUS_RANK.get((p.get("status") or "").lower(), 4)
        exact_rank = 0 if (p.get("project") or "").lower() == ql else 1
        return (status_rank, exact_rank, -(p.get("node_count") or 0), p.get("project") or "")

    def _match_project_rows(self, name: str) -> list[dict[str, Any]]:
        """Match project rows preferring status='active' on normalized collisions and surfacing siblings."""
        projects = self._fetchall("SELECT * FROM projects ORDER BY node_count DESC")
        q = (name or "").strip()
        if not q:
            return []
        ql = q.lower()
        qn = _normalize_name(q)

        # 1. Exact or normalized-exact matches (prefer active over legacy_archive/superseded!)
        norm_exact = [
            p for p in projects
            if p["project"].lower() == ql or (qn and _normalize_name(p["project"]) == qn)
        ]
        if norm_exact:
            norm_exact.sort(key=lambda p: self._project_sort_key(p, ql))
            seen = {p["project"] for p in norm_exact}
            # Also surface prefix/sibling matches (e.g. 'portfolio' -> 'portfolio projects', 'portfolio website')
            prefix_siblings = [
                p for p in projects
                if p["project"] not in seen
                and (
                    p["project"].lower().startswith(ql)
                    or (qn and _normalize_name(p["project"]).startswith(qn))
                )
            ]
            prefix_siblings.sort(key=lambda p: self._project_sort_key(p, ql))
            return norm_exact + prefix_siblings

        # 2. Prefix match
        prefix = [
            p for p in projects
            if p["project"].lower().startswith(ql)
            or (qn and _normalize_name(p["project"]).startswith(qn))
        ]
        if prefix:
            prefix.sort(key=lambda p: self._project_sort_key(p, ql))
            return prefix

        # 3. Substring match on project name or summary
        substr = [
            p for p in projects
            if ql in p["project"].lower()
            or (qn and qn in _normalize_name(p["project"]))
            or (p.get("summary") and ql in p["summary"].lower())
        ]
        substr.sort(key=lambda p: self._project_sort_key(p, ql))
        return substr

    def _rerank_node_score(
        self,
        node: dict[str, Any],
        raw_query: str,
        query_tokens: list[str],
    ) -> float:
        """Compute composite retrieval score balancing weighted BM25, semantic signal, and hub centrality."""
        ql = raw_query.strip().lower()
        qn = _normalize_name(raw_query)
        label = (node.get("label") or "").strip()
        label_lower = label.lower()
        clean_label = label[:-2] if label.endswith("()") else label
        clean_label_lower = clean_label.lower()
        clean_label_norm = _normalize_name(clean_label)

        origin = (node.get("origin") or "").lower()
        ftype = (node.get("file_type") or "").lower()
        project = node.get("project") or ""
        source_file = (node.get("source_file") or "").lower()
        rationale = (node.get("rationale") or "").strip()
        degree = max(0, int(node.get("degree") or 0))
        cross_deg = max(0, int(node.get("cross_project_degree") or 0))

        # SQLite bm25() is negative (more negative = stronger match)
        raw_bm25 = node.get("score")
        if raw_bm25 is None:
            raw_bm25 = node.get("bm25_score")
        bm25_pos = -float(raw_bm25) if raw_bm25 is not None else 0.0
        # Soft-cap extreme bm25 outliers so short-field length bias cannot dominate
        score = min(bm25_pos, 45.0)

        # Strong exact label / identifier match bonus (preserves AST symbol search precision)
        is_private_tiny_ast = (
            origin == "ast"
            and degree <= 2
            and clean_label.startswith("_")
            and clean_label_lower != ql
        )
        exact_label_match = (
            clean_label_lower == ql
            or label_lower == ql
            or (qn and clean_label_norm == qn and len(qn) >= 3 and not is_private_tiny_ast)
        )
        if exact_label_match:
            score += 28.0
        elif clean_label_lower.startswith(ql) and len(ql) >= 3:
            score += 15.0
        elif qn and len(qn) >= 4 and qn in clean_label_norm:
            score += 9.0
        elif query_tokens:
            label_toks = {t.lower() for t in sanitize_fts_tokens(clean_label)}
            q_toks = {t.lower() for t in query_tokens}
            if q_toks and q_toks.issubset(label_toks):
                score += 12.0

        # Project hub boost only when query actually targets that project's name
        proj_norm = _normalize_name(project)
        if label.startswith("Project:") and qn and proj_norm and (qn == proj_norm or proj_norm.startswith(qn)):
            score += 18.0

        # Semantic & hub centrality boost
        if origin == "semantic":
            score += 10.0
            if rationale:
                score += 3.5
        elif rationale and ftype != "rationale":
            score += 2.0

        score += 2.6 * math.log1p(degree)
        score += 1.6 * math.log1p(cross_deg)

        # Penalize external library symbols
        if project == "(external)":
            score -= 22.0

        # Penalize boilerplate config keys (package.json, tsconfig.json, lockfiles)
        if _is_config_source(source_file):
            score -= 22.0

        # Penalize SVG / image logo nodes unless user explicitly asked for logo/svg/image/icon
        wants_visual = any(w in ql for w in ("logo", "svg", "image", "icon", "photo", "diagram", "jpg", "png"))
        if not wants_visual and (ftype == "image" or source_file.endswith(".svg")):
            score -= 18.0

        # Penalize trivial AST rationale leaves (e.g. docstring comments with degree <= 2)
        if ftype == "rationale" and origin == "ast" and degree <= 2:
            score -= 16.0

        # Penalize 1-2 char AST identifiers (e.g. `$()`, `h()`, `g()`, `sm()`) unless explicitly queried
        if origin == "ast" and len(clean_label) <= 2 and clean_label_lower != ql:
            score -= 18.0

        # Mild penalty for low-degree non-exact AST leaves with no rationale
        if origin == "ast" and not exact_label_match and not rationale and degree <= 2:
            score -= 4.5

        return score

    def _project_hub_nodes(self, proj_name: str, limit: int = 6) -> list[dict[str, Any]]:
        """Return a project's canonical Project: hub node(s) or highest-degree semantic nodes."""
        return self._fetchall(
            """
            SELECT n.id, n.label, n.project, n.file_type, n.origin, n.source_file,
                   n.source_location, n.community_id, COALESCE(c.label, '') AS community_label,
                   n.degree, n.cross_project_degree, n.rationale
            FROM nodes n
            LEFT JOIN communities c ON c.community_id = n.community_id
            WHERE n.project = ?
            ORDER BY
                CASE WHEN n.label LIKE 'Project:%' THEN 0 ELSE 1 END ASC,
                CASE WHEN n.origin = 'semantic' THEN 0 ELSE 1 END ASC,
                CASE WHEN n.file_type IN ('concept', 'document') THEN 0 ELSE 1 END ASC,
                n.cross_project_degree DESC,
                n.degree DESC,
                n.id ASC
            LIMIT ?
            """,
            (proj_name, limit),
        )

    def _resolve_node(
        self,
        query: str,
        include_external: bool = True,
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Resolve an ID, project name, or label to the best matching node plus top alternatives."""
        q = (query or "").strip()
        if not q:
            return None, []

        base_select = """
            SELECT n.id, n.label, n.project, n.file_type, n.origin, n.source_file,
                   n.source_location, n.community_id, COALESCE(c.label, '') AS community_label,
                   n.degree, n.cross_project_degree, n.rationale
            FROM nodes n
            LEFT JOIN communities c ON c.community_id = n.community_id
        """

        # 1. Exact ID match
        row = self._fetchone(f"{base_select} WHERE n.id = ?", (q,))
        if row:
            return row, []

        # 2. Project name match (exact or normalized _/-/space, preferring status='active')
        ql = q.lower()
        qn = _normalize_name(q)
        if qn:
            all_projects = self._fetchall("SELECT * FROM projects ORDER BY node_count DESC")
            proj_exact = [
                p for p in all_projects
                if p["project"].lower() == ql or _normalize_name(p["project"]) == qn
            ]
            if not include_external:
                proj_exact = [p for p in proj_exact if p["project"] != "(external)"]
            if proj_exact:
                proj_exact.sort(key=lambda p: self._project_sort_key(p, ql))
                for proj in proj_exact:
                    hub_rows = self._project_hub_nodes(proj["project"], limit=6)
                    if hub_rows:
                        return hub_rows[0], hub_rows[1:]

        ext_order = "CASE WHEN n.project = '(external)' THEN 1 ELSE 0 END ASC"
        ext_where = "" if include_external else " AND n.project != '(external)'"
        tokens = sanitize_fts_tokens(q)

        # 3. Exact case-insensitive label match (preferring semantic/non-boilerplate/high degree)
        rows = self._fetchall(
            f"{base_select} WHERE LOWER(n.label) = LOWER(?){ext_where} "
            f"ORDER BY {ext_order}, CASE WHEN n.origin = 'semantic' THEN 0 ELSE 1 END ASC, n.degree DESC LIMIT 12",
            (q,),
        )
        if rows:
            rows.sort(key=lambda r: self._rerank_node_score(r, q, tokens), reverse=True)
            return rows[0], rows[1:6]

        # 4. Exact source_file or suffix match (escaped LIKE)
        escaped_q = _escape_like(q)
        rows = self._fetchall(
            f"{base_select} WHERE (n.source_file = ? OR n.source_file LIKE ? ESCAPE '\\'){ext_where} "
            f"ORDER BY {ext_order}, n.degree DESC LIMIT 12",
            (q, f"%/{escaped_q}"),
        )
        if rows:
            rows.sort(key=lambda r: self._rerank_node_score(r, q, tokens), reverse=True)
            return rows[0], rows[1:6]

        # 5. Weighted semantic-boosted BM25 + hub reranking
        bm25_expr = self._get_nodes_fts_bm25_expr()
        if tokens:
            is_single_ident = " " not in q and len(tokens) > 1
            modes = ("AND",) if is_single_ident else ("AND", "OR")
            q_tok_set = {t.lower() for t in tokens}
            min_or_overlap = max(2, math.ceil(len(q_tok_set) * 0.6))
            for mode in modes:
                match_expr = _build_smart_fts_match(q, mode=mode)
                if not match_expr:
                    continue
                try:
                    rows = self._fetchall(
                        f"""
                        SELECT n.id, n.label, n.project, n.file_type, n.origin, n.source_file,
                               n.source_location, n.community_id, COALESCE(c.label, '') AS community_label,
                               n.degree, n.cross_project_degree, n.rationale,
                               {bm25_expr} AS bm25_score
                        FROM nodes_fts
                        JOIN nodes n ON n.id = nodes_fts.id
                        LEFT JOIN communities c ON c.community_id = n.community_id
                        WHERE nodes_fts MATCH ?{ext_where}
                        ORDER BY {ext_order}, {bm25_expr} ASC, n.degree DESC
                        LIMIT 60
                        """,
                        (match_expr,),
                    )
                except sqlite3.OperationalError:
                    rows = []
                if rows and mode == "OR":
                    filtered_or: list[dict[str, Any]] = []
                    for r in rows:
                        hay = " ".join(
                            str(r.get(k) or "")
                            for k in ("label", "project", "source_file", "rationale", "community_label")
                        )
                        hay_toks = {t.lower() for t in sanitize_fts_tokens(hay)}
                        if len(q_tok_set & hay_toks) >= min_or_overlap:
                            filtered_or.append(r)
                    rows = filtered_or
                if rows:
                    rows.sort(key=lambda r: self._rerank_node_score(r, q, tokens), reverse=True)
                    return rows[0], rows[1:6]

        # 6. Escaped LIKE fallback
        like_pat = f"%{escaped_q}%"
        rows = self._fetchall(
            f"{base_select} "
            f"WHERE (n.label LIKE ? ESCAPE '\\' OR n.id LIKE ? ESCAPE '\\' OR n.source_file LIKE ? ESCAPE '\\')"
            f"{ext_where} "
            f"ORDER BY {ext_order}, n.degree DESC LIMIT 30",
            (like_pat, like_pat, like_pat),
        )
        if rows:
            rows.sort(key=lambda r: self._rerank_node_score(r, q, tokens), reverse=True)
            return rows[0], rows[1:6]
        return None, []

    # ------------------------------------------------------------------
    # Staleness Check
    # ------------------------------------------------------------------
    def check_staleness(self) -> dict[str, Any]:
        """Check whether graphify-out/graph.json is newer/modified relative to brain_graph.db."""
        meta = self._meta_dict()
        db_built_at = meta.get("built_at")
        db_sha = meta.get("graph_sha256")
        graph_path = self.db_path.parent / "graph.json"

        if not graph_path.exists():
            return {
                "stale": False,
                "reason": None,
                "db_built_at": db_built_at,
                "graph_mtime": None,
            }

        try:
            st = graph_path.stat()
        except OSError:
            return {
                "stale": False,
                "reason": None,
                "db_built_at": db_built_at,
                "graph_mtime": None,
            }

        graph_mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        graph_mtime_iso = graph_mtime_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        built_at_ts: float | None = None
        if db_built_at:
            try:
                built_dt = datetime.fromisoformat(db_built_at.replace("Z", "+00:00"))
                if built_dt.tzinfo is None:
                    built_dt = built_dt.replace(tzinfo=timezone.utc)
                built_at_ts = built_dt.timestamp()
            except ValueError:
                built_at_ts = None

        # Fast path: if graph.json mtime is strictly older than db built_at (with 1s margin), not stale
        if built_at_ts is not None and st.st_mtime < built_at_ts - 1.0:
            return {
                "stale": False,
                "reason": None,
                "db_built_at": db_built_at,
                "graph_mtime": graph_mtime_iso,
            }

        # graph.json mtime is >= built_at (or built_at missing): confirm via SHA-256 if available
        if db_sha:
            try:
                h = hashlib.sha256()
                with graph_path.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                actual_sha = h.hexdigest()
            except OSError:
                return {
                    "stale": False,
                    "reason": None,
                    "db_built_at": db_built_at,
                    "graph_mtime": graph_mtime_iso,
                }
            if actual_sha != db_sha:
                return {
                    "stale": True,
                    "reason": (
                        "graph.json has changed since brain_graph.db was built "
                        "(SHA-256 mismatch). Rebuild with: brain-graph build"
                    ),
                    "db_built_at": db_built_at,
                    "graph_mtime": graph_mtime_iso,
                }
            return {
                "stale": False,
                "reason": None,
                "db_built_at": db_built_at,
                "graph_mtime": graph_mtime_iso,
            }

        if built_at_ts is not None and st.st_mtime > built_at_ts:
            return {
                "stale": True,
                "reason": (
                    "graph.json mtime is newer than brain_graph.db built_at. "
                    "Rebuild with: brain-graph build"
                ),
                "db_built_at": db_built_at,
                "graph_mtime": graph_mtime_iso,
            }

        return {
            "stale": False,
            "reason": None,
            "db_built_at": db_built_at,
            "graph_mtime": graph_mtime_iso,
        }

    # ------------------------------------------------------------------
    # 1. about
    # ------------------------------------------------------------------
    def about(self) -> dict[str, Any]:
        meta = self._meta_dict()
        if self.config.owner.name and "owner_name" not in meta:
            meta["owner_name"] = self.config.owner.name
        staleness = self.check_staleness()
        about_rows = self._fetchall(
            "SELECT id, category, subject, fact, project, source_file, node_id, confidence "
            "FROM v_about_me ORDER BY category, id"
        )
        by_category: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
        for row in about_rows:
            by_category[row["category"]].append(row)

        projects = self._fetchall("SELECT * FROM v_project_summary")
        risks = self._fetchall(
            "SELECT id, category, subject, fact, project, source_file, node_id, confidence "
            "FROM v_open_risks_and_contradictions ORDER BY project, id"
        )
        risks.sort(key=_risk_priority_key)

        generic_placeholders = ",".join("?" for _ in _GENERIC_JS_GLOBAL_SYMBOLS)
        cross_hubs = self._fetchall(
            f"""
            SELECT n.id, n.label, n.project, n.file_type, n.origin, n.degree, n.cross_project_degree,
                   COALESCE(c.label, '') AS community_label, n.source_file
            FROM nodes n
            LEFT JOIN communities c ON c.community_id = n.community_id
            WHERE n.cross_project_degree > 0
              AND n.project != '(external)'
              AND (
                    n.origin = 'semantic'
                    OR (
                        UPPER(n.label) NOT IN ({generic_placeholders})
                        AND LOWER(COALESCE(n.source_file, '')) NOT LIKE '%package.json'
                        AND LOWER(COALESCE(n.source_file, '')) NOT LIKE '%tsconfig.json'
                    )
              )
            ORDER BY n.cross_project_degree DESC,
                     CASE WHEN n.origin = 'semantic' THEN 0 ELSE 1 END ASC,
                     n.degree DESC
            LIMIT 10
            """,
            tuple(sorted(_GENERIC_JS_GLOBAL_SYMBOLS)),
        )

        cross_links_count = self._fetchone("SELECT COUNT(*) AS cnt FROM v_cross_project_links")

        saved_memories: list[dict[str, Any]] = []
        mem_store = self._get_memory_store()
        if mem_store is not None:
            try:
                saved_memories = mem_store.list_memories(limit=20)
            except Exception:
                saved_memories = []

        return {
            "meta": meta,
            "staleness": staleness,
            "identity": by_category.get("identity", []),
            "career": by_category.get("career", []),
            "family_brand": by_category.get("family_brand", []),
            "projects": projects,
            "top_cross_project_hubs": cross_hubs,
            "cross_project_link_count": cross_links_count["cnt"] if cross_links_count else 0,
            "open_risks_and_contradictions": risks,
            "saved_memories": saved_memories,
        }

    # ------------------------------------------------------------------
    # 2. search
    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        limit: int = 15,
        project: str | None = None,
        file_type: str | None = None,
    ) -> dict[str, Any]:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        limit = min(limit, 100)

        q = (query or "").strip()
        if not q:
            return {
                "query": q,
                "filters": {"project": project, "file_type": file_type, "limit": limit},
                "facts": [],
                "nodes": [],
                "memories": [],
                "match_strategy": {"facts": "empty", "nodes": "empty"},
            }

        resolved_project = None
        if project:
            matches = self._match_project_rows(project)
            resolved_project = matches[0]["project"] if matches else project

        tokens = sanitize_fts_tokens(q)
        escaped_q = _escape_like(q)
        fact_limit = min(limit, 15)

        # --- Search facts_fts ---
        facts: list[dict[str, Any]] = []
        facts_strategy = "none"
        fact_proj_clause = " AND LOWER(COALESCE(pf.project, '')) = LOWER(?)" if resolved_project else ""
        fact_proj_params: tuple[Any, ...] = (resolved_project,) if resolved_project else ()
        facts_bm25_expr = self._get_facts_fts_bm25_expr()

        if tokens and not file_type:
            for mode in ("AND", "OR", "PREFIX_OR"):
                match_expr = _build_smart_fts_match(q, mode=mode)
                if not match_expr:
                    continue
                try:
                    facts = self._fetchall(
                        f"""
                        SELECT pf.id, pf.category, pf.subject, pf.fact, pf.project,
                               pf.source_file, pf.node_id, pf.confidence,
                               {facts_bm25_expr} AS score
                        FROM facts_fts
                        JOIN profile_facts pf ON pf.id = facts_fts.fact_id
                        WHERE facts_fts MATCH ?{fact_proj_clause}
                        ORDER BY {facts_bm25_expr} ASC
                        LIMIT ?
                        """,
                        (match_expr, *fact_proj_params, fact_limit),
                    )
                except sqlite3.OperationalError:
                    facts = []
                if facts:
                    facts_strategy = f"fts5_{mode.lower()}"
                    break

        if not facts and not file_type:
            like_pat = f"%{escaped_q}%"
            facts = self._fetchall(
                f"""
                SELECT pf.id, pf.category, pf.subject, pf.fact, pf.project,
                       pf.source_file, pf.node_id, pf.confidence,
                       NULL AS score
                FROM profile_facts pf
                WHERE (pf.subject LIKE ? ESCAPE '\\' OR pf.fact LIKE ? ESCAPE '\\'
                       OR COALESCE(pf.project, '') LIKE ? ESCAPE '\\'){fact_proj_clause}
                ORDER BY pf.id ASC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, *fact_proj_params, fact_limit),
            )
            if facts:
                facts_strategy = "like_fallback"

        # --- Search nodes_fts with weighted BM25 + semantic/hub reranking ---
        node_filters = []
        node_filter_params: list[Any] = []
        if resolved_project:
            node_filters.append("LOWER(n.project) = LOWER(?)")
            node_filter_params.append(resolved_project)
        if file_type:
            node_filters.append("LOWER(COALESCE(n.file_type, '')) = LOWER(?)")
            node_filter_params.append(file_type.strip())
        node_where_extra = (" AND " + " AND ".join(node_filters)) if node_filters else ""

        nodes: list[dict[str, Any]] = []
        nodes_strategy = "none"
        nodes_bm25_expr = self._get_nodes_fts_bm25_expr()
        pool_limit = min(max(limit * 8, 100), 350)

        if tokens:
            for mode in ("AND", "OR", "PREFIX_OR"):
                match_expr = _build_smart_fts_match(q, mode=mode)
                if not match_expr:
                    continue
                try:
                    candidates = self._fetchall(
                        f"""
                        SELECT n.id, n.label, n.project, n.file_type, n.origin,
                               n.source_file, n.source_location, n.community_id,
                               COALESCE(c.label, '') AS community_label,
                               n.degree, n.cross_project_degree, n.rationale,
                               {nodes_bm25_expr} AS score
                        FROM nodes_fts
                        JOIN nodes n ON n.id = nodes_fts.id
                        LEFT JOIN communities c ON c.community_id = n.community_id
                        WHERE nodes_fts MATCH ?{node_where_extra}
                        ORDER BY
                            CASE WHEN n.project = '(external)' THEN 1 ELSE 0 END ASC,
                            {nodes_bm25_expr} ASC,
                            n.degree DESC
                        LIMIT ?
                        """,
                        (match_expr, *node_filter_params, pool_limit),
                    )
                except sqlite3.OperationalError:
                    candidates = []
                if candidates:
                    candidates.sort(
                        key=lambda r: (
                            self._rerank_node_score(r, q, tokens),
                            r.get("degree") or 0,
                        ),
                        reverse=True,
                    )
                    nodes = candidates[:limit]
                    nodes_strategy = f"fts5_{mode.lower()}"
                    break

        if not nodes:
            like_pat = f"%{escaped_q}%"
            candidates = self._fetchall(
                f"""
                SELECT n.id, n.label, n.project, n.file_type, n.origin,
                       n.source_file, n.source_location, n.community_id,
                       COALESCE(c.label, '') AS community_label,
                       n.degree, n.cross_project_degree, n.rationale,
                       NULL AS score
                FROM nodes n
                LEFT JOIN communities c ON c.community_id = n.community_id
                WHERE (n.label LIKE ? ESCAPE '\\' OR COALESCE(n.rationale, '') LIKE ? ESCAPE '\\'
                       OR COALESCE(n.source_file, '') LIKE ? ESCAPE '\\' OR n.id LIKE ? ESCAPE '\\')
                      {node_where_extra}
                ORDER BY
                    CASE WHEN n.project = '(external)' THEN 1 ELSE 0 END ASC,
                    n.degree DESC
                LIMIT ?
                """,
                (like_pat, like_pat, like_pat, like_pat, *node_filter_params, pool_limit),
            )
            if candidates:
                candidates.sort(
                    key=lambda r: (
                        self._rerank_node_score(r, q, tokens),
                        r.get("degree") or 0,
                    ),
                    reverse=True,
                )
                nodes = candidates[:limit]
                nodes_strategy = "like_fallback"

        # Enrich top hits with their top 3 neighbors
        for idx, node in enumerate(nodes):
            if idx < min(limit, 15):
                node["top_neighbors"] = self._top_neighbors_for_node(node["id"], limit=3)
            else:
                node["top_neighbors"] = []

        # --- Search persistent MemoryStore if available ---
        memories: list[dict[str, Any]] = []
        if not file_type:
            mem_store = self._get_memory_store()
            if mem_store is not None:
                try:
                    memories = mem_store.search(q, project=resolved_project, limit=min(limit, 10))
                except Exception:
                    memories = []

        return {
            "query": q,
            "filters": {
                "project": resolved_project or project,
                "file_type": file_type,
                "limit": limit,
            },
            "match_strategy": {"facts": facts_strategy, "nodes": nodes_strategy},
            "facts": facts,
            "nodes": nodes,
            "memories": memories,
        }

    # ------------------------------------------------------------------
    # 3. project
    # ------------------------------------------------------------------
    def project(self, name: str) -> dict[str, Any]:
        matches = self._match_project_rows(name)
        if not matches:
            available = [
                r["project"]
                for r in self._fetchall("SELECT project FROM projects ORDER BY node_count DESC")
            ]
            return {
                "found": False,
                "query": name,
                "error": f"No project matching '{name}' found.",
                "available_projects": available,
            }

        proj = matches[0]
        proj_name = proj["project"]
        other_matches = [m["project"] for m in matches[1:]]

        # Filter package.json / tsconfig.json config keys out of top god nodes
        god_nodes = self._fetchall(
            """
            SELECT n.id, n.label, n.file_type, n.origin, n.degree, n.cross_project_degree,
                   COALESCE(c.label, '') AS community_label, n.source_file, n.rationale
            FROM nodes n
            LEFT JOIN communities c ON c.community_id = n.community_id
            WHERE n.project = ?
              AND LOWER(COALESCE(n.source_file, '')) NOT LIKE '%/package.json'
              AND LOWER(COALESCE(n.source_file, '')) != 'package.json'
              AND LOWER(COALESCE(n.source_file, '')) NOT LIKE '%/tsconfig.json'
              AND LOWER(COALESCE(n.source_file, '')) != 'tsconfig.json'
              AND LOWER(COALESCE(n.source_file, '')) NOT LIKE '%/package-lock.json'
              AND LOWER(COALESCE(n.source_file, '')) NOT LIKE '%/jsconfig.json'
            ORDER BY n.degree DESC, n.cross_project_degree DESC, n.id ASC
            LIMIT 10
            """,
            (proj_name,),
        )
        if not god_nodes:
            god_nodes = self._fetchall(
                """
                SELECT n.id, n.label, n.file_type, n.origin, n.degree, n.cross_project_degree,
                       COALESCE(c.label, '') AS community_label, n.source_file, n.rationale
                FROM nodes n
                LEFT JOIN communities c ON c.community_id = n.community_id
                WHERE n.project = ?
                ORDER BY n.degree DESC, n.cross_project_degree DESC, n.id ASC
                LIMIT 10
                """,
                (proj_name,),
            )

        semantic_concepts = self._fetchall(
            """
            SELECT n.id, n.label, n.file_type, n.degree, n.source_file, n.rationale,
                   COALESCE(c.label, '') AS community_label
            FROM nodes n
            LEFT JOIN communities c ON c.community_id = n.community_id
            WHERE n.project = ?
              AND n.rationale IS NOT NULL AND TRIM(n.rationale) != ''
            ORDER BY n.degree DESC, n.id ASC
            LIMIT 20
            """,
            (proj_name,),
        )

        communities = self._fetchall(
            """
            SELECT c.community_id, c.label, COUNT(n.id) AS project_nodes, c.node_count AS total_nodes
            FROM nodes n
            JOIN communities c ON c.community_id = n.community_id
            WHERE n.project = ?
            GROUP BY c.community_id, c.label, c.node_count
            ORDER BY project_nodes DESC, c.community_id ASC
            LIMIT 12
            """,
            (proj_name,),
        )

        hyperedges = self._fetchall(
            """
            SELECT h.id, h.label, h.relation, h.confidence, h.source_file,
                   h.node_count, COUNT(hm.node_id) AS project_member_count
            FROM hyperedges h
            JOIN hyperedge_members hm ON hm.hyperedge_id = h.id
            JOIN nodes n ON n.id = hm.node_id
            WHERE n.project = ?
            GROUP BY h.id, h.label, h.relation, h.confidence, h.source_file, h.node_count
            ORDER BY project_member_count DESC, h.node_count DESC
            LIMIT 20
            """,
            (proj_name,),
        )

        # Aggregate linked_projects over ALL cross-project edges BEFORE applying LIMIT 25
        linked_projects_rows = self._fetchall(
            """
            SELECT
                CASE WHEN source_project = ? THEN target_project ELSE source_project END AS project,
                COUNT(*) AS edge_count
            FROM edges
            WHERE source_project != target_project
              AND (source_project = ? OR target_project = ?)
              AND source_project != '(external)'
              AND target_project != '(external)'
            GROUP BY project
            ORDER BY edge_count DESC, project ASC
            """,
            (proj_name, proj_name, proj_name),
        )
        total_cross_links = sum(r["edge_count"] for r in linked_projects_rows)

        cross_project_links = self._fetchall(
            """
            SELECT source_id, source_label, source_project, relation,
                   target_id, target_label, target_project,
                   confidence, confidence_score, source_file
            FROM v_node_neighborhood
            WHERE source_project != target_project
              AND (source_project = ? OR target_project = ?)
              AND source_project != '(external)'
              AND target_project != '(external)'
            ORDER BY COALESCE(confidence_score, 0.5) DESC
            LIMIT 25
            """,
            (proj_name, proj_name),
        )

        facts = self._fetchall(
            """
            SELECT id, category, subject, fact, source_file, confidence
            FROM profile_facts
            WHERE LOWER(COALESCE(project, '')) = LOWER(?)
              AND category != 'risk_or_contradiction'
            ORDER BY category, id
            """,
            (proj_name,),
        )

        # Match project risks by exact project OR normalized space/-/_ variants (escaping LIKE wildcards)
        variants_raw = [
            proj_name,
            re.sub(r"[-_]+", " ", proj_name).strip(),
            re.sub(r"[\s-]+", "_", proj_name).strip(),
            re.sub(r"[\s_]+", "-", proj_name).strip(),
        ]
        seen_v: set[str] = set()
        variants: list[str] = []
        for v in variants_raw:
            vl = v.lower()
            if vl and vl not in seen_v:
                seen_v.add(vl)
                variants.append(vl)

        risk_clauses = ["LOWER(COALESCE(project, '')) = LOWER(?)"]
        risk_params: list[Any] = [proj_name]
        # Match text mentions for named workspace projects (avoid over-matching generic 'brain'/'(root)')
        if proj_name.lower() not in ("(root)", "(external)"):
            for v in variants:
                if len(v) < 3:
                    continue
                if proj_name.lower() == "brain" and v == "brain":
                    continue
                esc = _escape_like(v)
                pat = f"%{esc}%"
                risk_clauses.append("LOWER(COALESCE(project, '')) = ?")
                risk_params.append(v)
                risk_clauses.append("LOWER(subject) LIKE ? ESCAPE '\\'")
                risk_params.append(pat)
                risk_clauses.append("LOWER(fact) LIKE ? ESCAPE '\\'")
                risk_params.append(pat)

        risks = self._fetchall(
            f"""
            SELECT id, subject, fact, project, source_file, confidence
            FROM v_open_risks_and_contradictions
            WHERE {' OR '.join(risk_clauses)}
            ORDER BY id
            """,
            tuple(risk_params),
        )
        risks.sort(key=_risk_priority_key)

        return {
            "found": True,
            "query": name,
            "project": proj,
            "other_matches": other_matches,
            "facts": facts,
            "top_god_nodes": god_nodes,
            "top_communities": communities,
            "semantic_concepts": semantic_concepts,
            "hyperedges": hyperedges,
            "total_cross_project_links": total_cross_links,
            "linked_projects": linked_projects_rows,
            "cross_project_links": cross_project_links,
            "risks_and_contradictions": risks,
        }

    # ------------------------------------------------------------------
    # 4. neighbors
    # ------------------------------------------------------------------
    def neighbors(
        self,
        id_or_label: str,
        depth: int = 1,
        limit: int = 30,
    ) -> dict[str, Any]:
        if depth not in (1, 2):
            raise ValueError("depth must be 1 or 2")
        if limit < 1:
            raise ValueError("limit must be >= 1")
        limit = min(limit, 200)

        root, candidates = self._resolve_node(id_or_label, include_external=True)
        if not root:
            return {
                "found": False,
                "query": id_or_label,
                "error": f"No node matching '{id_or_label}' found.",
            }

        visited: set[str] = {root["id"]}
        frontier: list[dict[str, Any]] = [root]
        layers: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
        totals: dict[int, int] = {1: 0, 2: 0}

        for current_depth in range(1, depth + 1):
            if not frontier:
                break
            frontier_ids = [n["id"] for n in frontier]
            frontier_map = {n["id"]: n for n in frontier}
            placeholders = ",".join("?" for _ in frontier_ids)
            sql = f"""
                SELECT
                    e.source_id, e.target_id, e.relation, e.confidence,
                    e.confidence_score, e.source_file,
                    CASE
                        WHEN e.source_project != e.target_project
                         AND e.source_project != '(external)'
                         AND e.target_project != '(external)'
                        THEN 1 ELSE 0
                    END AS is_cross_project,
                    ns.label AS source_label, ns.project AS source_project,
                    ns.file_type AS source_file_type, ns.degree AS source_degree,
                    ns.source_file AS source_node_file,
                    nt.label AS target_label, nt.project AS target_project,
                    nt.file_type AS target_file_type, nt.degree AS target_degree,
                    nt.source_file AS target_node_file
                FROM edges e
                JOIN nodes ns ON ns.id = e.source_id
                JOIN nodes nt ON nt.id = e.target_id
                WHERE e.source_id IN ({placeholders}) OR e.target_id IN ({placeholders})
            """
            edge_rows = self._fetchall(sql, tuple(frontier_ids) + tuple(frontier_ids))

            best_per_neighbor: dict[str, dict[str, Any]] = {}
            for er in edge_rows:
                if er["source_id"] in frontier_map and er["target_id"] not in visited:
                    via = frontier_map[er["source_id"]]
                    nb_id = er["target_id"]
                    entry = {
                        "depth": current_depth,
                        "id": nb_id,
                        "label": er["target_label"],
                        "project": er["target_project"],
                        "file_type": er["target_file_type"],
                        "degree": er["target_degree"],
                        "node_source_file": er["target_node_file"],
                        "direction": "->",
                        "relation": er["relation"],
                        "confidence": er["confidence"],
                        "confidence_score": er["confidence_score"],
                        "edge_source_file": er["source_file"],
                        "is_cross_project": bool(er["is_cross_project"]),
                        "via_id": via["id"],
                        "via_label": via["label"],
                    }
                elif er["target_id"] in frontier_map and er["source_id"] not in visited:
                    via = frontier_map[er["target_id"]]
                    nb_id = er["source_id"]
                    entry = {
                        "depth": current_depth,
                        "id": nb_id,
                        "label": er["source_label"],
                        "project": er["source_project"],
                        "file_type": er["source_file_type"],
                        "degree": er["source_degree"],
                        "node_source_file": er["source_node_file"],
                        "direction": "<-",
                        "relation": er["relation"],
                        "confidence": er["confidence"],
                        "confidence_score": er["confidence_score"],
                        "edge_source_file": er["source_file"],
                        "is_cross_project": bool(er["is_cross_project"]),
                        "via_id": via["id"],
                        "via_label": via["label"],
                    }
                else:
                    continue

                prev = best_per_neighbor.get(nb_id)
                conf_val = entry["confidence_score"] if entry["confidence_score"] is not None else 0.5
                score = (
                    0 if entry["project"] == "(external)" else 1,
                    1 if entry["is_cross_project"] else 0,
                    conf_val,
                    entry["degree"] or 0,
                )
                if prev is None or score > prev["_score"]:
                    entry["_score"] = score
                    best_per_neighbor[nb_id] = entry

            ranked = sorted(best_per_neighbor.values(), key=lambda x: x["_score"], reverse=True)
            for item in ranked:
                item.pop("_score", None)

            # Record true pre-cap total found for this layer
            totals[current_depth] = len(ranked)

            layer_cap = limit if current_depth == depth else max(limit, 40)
            kept = ranked[:layer_cap]
            layers[current_depth] = kept
            for item in kept:
                visited.add(item["id"])
            frontier = [{"id": item["id"], "label": item["label"]} for item in kept[:25]]

        combined: list[dict[str, Any]] = []
        if depth == 1:
            combined = layers[1][:limit]
        else:
            if limit == 1:
                d1_cap = min(len(layers[1]), 1)
                d2_cap = 0
            else:
                d1_cap = min(len(layers[1]), max(1, limit // 2))
                d2_cap = min(len(layers[2]), limit - d1_cap)
                # Backfill remaining budget with depth-1 if depth-2 had fewer items
                if d1_cap + d2_cap < limit and len(layers[1]) > d1_cap:
                    d1_cap = min(len(layers[1]), limit - d2_cap)
            combined = layers[1][:d1_cap] + layers[2][:d2_cap]

        return {
            "found": True,
            "query": id_or_label,
            "depth": depth,
            "limit": limit,
            "root": root,
            "alternate_matches": [
                {"id": c["id"], "label": c["label"], "project": c["project"], "degree": c["degree"]}
                for c in candidates[:5]
            ],
            "total_depth1_found": totals[1],
            "total_depth2_found": totals[2],
            "neighbors": combined,
        }

    # ------------------------------------------------------------------
    # 5. path
    # ------------------------------------------------------------------
    def _resolve_endpoint(self, query: str, include_external: bool) -> dict[str, Any]:
        """Resolve an endpoint as either an exact node, a project node-set, or best weighted node."""
        q = (query or "").strip()
        if not q:
            return {"kind": "missing", "query": q, "node_ids": set()}

        # 1. Exact node ID
        exact_id = self._fetchone(
            "SELECT id, label, project, file_type, source_file, degree FROM nodes WHERE id = ?",
            (q,),
        )
        if exact_id:
            return {"kind": "node", "query": q, "node": exact_id, "node_ids": {exact_id["id"]}}

        # 2. Exact/normalized project name match (preferring status='active' over legacy_archive/superseded)
        projects = self._fetchall("SELECT * FROM projects ORDER BY node_count DESC")
        ql = q.lower()
        qn = _normalize_name(q)
        exact_proj = [
            p for p in projects
            if p["project"].lower() == ql or (qn and _normalize_name(p["project"]) == qn)
        ]
        if exact_proj:
            exact_proj.sort(key=lambda p: self._project_sort_key(p, ql))
            for ep_proj in exact_proj:
                proj_name = ep_proj["project"]
                p_nodes = self._fetchall(
                    "SELECT id FROM nodes WHERE project = ? ORDER BY cross_project_degree DESC, degree DESC, id ASC",
                    (proj_name,),
                )
                if p_nodes:
                    return {
                        "kind": "project",
                        "query": q,
                        "project": proj_name,
                        "node_ids": {r["id"] for r in p_nodes},
                        "ordered_ids": [r["id"] for r in p_nodes],
                    }

        # 3. Node resolution by exact label / weighted semantic BM25 / LIKE
        node, alts = self._resolve_node(q, include_external=include_external)
        if node:
            return {
                "kind": "node",
                "query": q,
                "node": node,
                "alternate_matches": alts[:3],
                "node_ids": {node["id"]},
            }

        # 4. Fuzzy project fallback
        fuzzy_proj = self._match_project_rows(q)
        if fuzzy_proj:
            for fp in fuzzy_proj:
                proj_name = fp["project"]
                p_nodes = self._fetchall(
                    "SELECT id FROM nodes WHERE project = ? ORDER BY cross_project_degree DESC, degree DESC, id ASC",
                    (proj_name,),
                )
                if p_nodes:
                    return {
                        "kind": "project",
                        "query": q,
                        "project": proj_name,
                        "node_ids": {r["id"] for r in p_nodes},
                        "ordered_ids": [r["id"] for r in p_nodes],
                    }

        return {"kind": "missing", "query": q, "node_ids": set()}

    def path(
        self,
        src: str,
        dst: str,
        max_depth: int = 6,
        include_external: bool = False,
    ) -> dict[str, Any]:
        if max_depth < 1 or max_depth > 15:
            raise ValueError("max_depth must be between 1 and 15")

        ep_from = self._resolve_endpoint(src, include_external=include_external)
        ep_to = self._resolve_endpoint(dst, include_external=include_external)

        if ep_from["kind"] == "missing" or ep_to["kind"] == "missing":
            missing = []
            if ep_from["kind"] == "missing":
                missing.append(f"from='{src}'")
            if ep_to["kind"] == "missing":
                missing.append(f"to='{dst}'")
            return {
                "found": False,
                "from_query": src,
                "to_query": dst,
                "error": f"Could not resolve endpoint(s): {', '.join(missing)}",
            }

        start_ids: set[str] = ep_from["node_ids"]
        goal_ids: set[str] = ep_to["node_ids"]

        # Allow external edges if explicitly requested or either endpoint lives in (external)
        allow_ext = bool(
            include_external
            or ep_from.get("project") == "(external)"
            or ep_to.get("project") == "(external)"
            or (ep_from.get("node") and ep_from["node"].get("project") == "(external)")
            or (ep_to.get("node") and ep_to["node"].get("project") == "(external)")
        )

        # Direct overlap check (same node or same project): pick highest-degree hub deterministically
        overlap = sorted(start_ids & goal_ids)
        if overlap:
            placeholders = ",".join("?" for _ in overlap)
            node_row = self._fetchone(
                f"""
                SELECT n.id, n.label, n.project, n.file_type, n.source_file, n.degree,
                       COALESCE(c.label, '') AS community_label
                FROM nodes n
                LEFT JOIN communities c ON c.community_id = n.community_id
                WHERE n.id IN ({placeholders})
                ORDER BY
                    CASE WHEN n.label LIKE 'Project:%' THEN 0 ELSE 1 END ASC,
                    CASE WHEN n.origin = 'semantic' THEN 0 ELSE 1 END ASC,
                    n.degree DESC,
                    n.id ASC
                LIMIT 1
                """,
                tuple(overlap),
            )
            return {
                "found": True,
                "hops": 0,
                "max_depth": max_depth,
                "include_external": allow_ext,
                "from_resolved": self._endpoint_summary(ep_from),
                "to_resolved": self._endpoint_summary(ep_to),
                "nodes": [node_row] if node_row else [],
                "edges": [],
            }

        # Build compact undirected adjacency list in memory (~12k edges -> fast)
        edge_sql = """
            SELECT source_id, target_id, relation, confidence, confidence_score,
                   source_file, source_project, target_project
            FROM edges
        """
        if not allow_ext:
            edge_sql += " WHERE source_project != '(external)' AND target_project != '(external)'"

        adj: dict[str, list[tuple[str, dict[str, Any]]]] = collections.defaultdict(list)
        for row in self.conn.execute(edge_sql):
            s_id, t_id = row["source_id"], row["target_id"]
            if s_id == t_id:
                continue
            is_cross = bool(
                row["source_project"] != row["target_project"]
                and row["source_project"] != "(external)"
                and row["target_project"] != "(external)"
            )
            meta_fwd = {
                "from_id": s_id,
                "to_id": t_id,
                "direction": "->",
                "relation": row["relation"],
                "confidence": row["confidence"],
                "confidence_score": row["confidence_score"],
                "source_file": row["source_file"],
                "is_cross_project": is_cross,
            }
            meta_rev = {
                "from_id": t_id,
                "to_id": s_id,
                "direction": "<-",
                "relation": row["relation"],
                "confidence": row["confidence"],
                "confidence_score": row["confidence_score"],
                "source_file": row["source_file"],
                "is_cross_project": is_cross,
            }
            adj[s_id].append((t_id, meta_fwd))
            adj[t_id].append((s_id, meta_rev))

        # Standard BFS (multi-source if project endpoint)
        queue: collections.deque[tuple[str, int]] = collections.deque()
        parent: dict[str, tuple[str | None, dict[str, Any] | None]] = {}

        ordered_starts = ep_from.get("ordered_ids") or sorted(start_ids)
        for sid in ordered_starts:
            parent[sid] = (None, None)
            queue.append((sid, 0))

        reached: str | None = None
        while queue:
            curr, dist = queue.popleft()
            if dist >= max_depth:
                continue
            for nxt, edge_meta in adj.get(curr, ()):
                if nxt in parent:
                    continue
                parent[nxt] = (curr, edge_meta)
                if nxt in goal_ids:
                    reached = nxt
                    break
                queue.append((nxt, dist + 1))
            if reached is not None:
                break

        if reached is None:
            hint = ""
            if not allow_ext:
                hint = " Try retrying with include_external=true or a higher max_depth."
            return {
                "found": False,
                "hops": None,
                "max_depth": max_depth,
                "include_external": allow_ext,
                "from_resolved": self._endpoint_summary(ep_from),
                "to_resolved": self._endpoint_summary(ep_to),
                "message": f"No path found within {max_depth} hops.{hint}",
            }

        # Reconstruct chain
        node_chain_ids: list[str] = []
        edge_chain: list[dict[str, Any]] = []
        cur_id: str | None = reached
        while cur_id is not None:
            node_chain_ids.append(cur_id)
            prev_id, edge_meta = parent[cur_id]
            if edge_meta is not None:
                edge_chain.append(edge_meta)
            cur_id = prev_id
        node_chain_ids.reverse()
        edge_chain.reverse()

        placeholders = ",".join("?" for _ in node_chain_ids)
        node_rows = {
            r["id"]: r
            for r in self._fetchall(
                f"""
                SELECT n.id, n.label, n.project, n.file_type, n.source_file, n.degree,
                       COALESCE(c.label, '') AS community_label
                FROM nodes n
                LEFT JOIN communities c ON c.community_id = n.community_id
                WHERE n.id IN ({placeholders})
                """,
                tuple(node_chain_ids),
            )
        }
        nodes_ordered = [node_rows[nid] for nid in node_chain_ids if nid in node_rows]

        for e in edge_chain:
            e["from_label"] = node_rows.get(e["from_id"], {}).get("label", e["from_id"])
            e["from_project"] = node_rows.get(e["from_id"], {}).get("project", "")
            e["to_label"] = node_rows.get(e["to_id"], {}).get("label", e["to_id"])
            e["to_project"] = node_rows.get(e["to_id"], {}).get("project", "")

        return {
            "found": True,
            "hops": len(edge_chain),
            "max_depth": max_depth,
            "include_external": allow_ext,
            "from_resolved": self._endpoint_summary(ep_from),
            "to_resolved": self._endpoint_summary(ep_to),
            "nodes": nodes_ordered,
            "edges": edge_chain,
        }

    @staticmethod
    def _endpoint_summary(ep: dict[str, Any]) -> dict[str, Any]:
        if ep["kind"] == "project":
            return {"kind": "project", "project": ep["project"], "node_count": len(ep["node_ids"])}
        if ep["kind"] == "node":
            n = ep["node"]
            return {"kind": "node", "id": n["id"], "label": n["label"], "project": n["project"]}
        return {"kind": "missing", "query": ep.get("query", "")}

    # ------------------------------------------------------------------
    # 6. sql
    # ------------------------------------------------------------------
    def sql(self, query: str, limit: int = 100) -> dict[str, Any]:
        if limit < 1:
            raise ValueError("limit must be >= 1")
        limit = min(limit, 1000)
        clean_sql = validate_readonly_sql(query)
        cur = self.conn.execute(clean_sql)
        raw_columns = [d[0] for d in (cur.description or [])]
        columns = _disambiguate_columns(raw_columns)
        raw_rows = cur.fetchmany(limit + 1)
        truncated = len(raw_rows) > limit
        if truncated:
            raw_rows = raw_rows[:limit]
        row_tuples = [tuple(row[idx] for idx in range(len(columns))) for row in raw_rows]
        rows = [
            {col: _sanitize_json_value(vals[idx]) for idx, col in enumerate(columns)}
            for vals in row_tuples
        ]
        return {
            "sql": clean_sql,
            "columns": columns,
            "row_count": len(rows),
            "limit": limit,
            "truncated": truncated,
            "rows": rows,
        }

    # ------------------------------------------------------------------
    # 7. schema
    # ------------------------------------------------------------------
    def schema(self) -> dict[str, Any]:
        meta = self._meta_dict()
        objects = self._fetchall(
            """
            SELECT type, name, sql
            FROM sqlite_master
            WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\'
              AND name NOT LIKE '%\\_data' ESCAPE '\\'
              AND name NOT LIKE '%\\_idx' ESCAPE '\\'
              AND name NOT LIKE '%\\_content' ESCAPE '\\'
              AND name NOT LIKE '%\\_docsize' ESCAPE '\\'
              AND name NOT LIKE '%\\_config' ESCAPE '\\'
            ORDER BY
                CASE type WHEN 'table' THEN 1 WHEN 'view' THEN 2 WHEN 'index' THEN 3 ELSE 4 END,
                name
            """
        )

        tables: list[dict[str, Any]] = []
        fts_tables: list[dict[str, Any]] = []
        views: list[dict[str, Any]] = []

        for obj in objects:
            otype = obj["type"]
            name = obj["name"]
            ddl = obj["sql"] or ""
            if otype == "table":
                cols = self._fetchall(f'PRAGMA table_info("{name}")')
                col_list = [
                    {
                        "name": c["name"],
                        "type": c["type"] or "TEXT",
                        "pk": bool(c["pk"]),
                        "notnull": bool(c["notnull"]),
                    }
                    for c in cols
                ]
                is_fts = "USING fts5" in ddl.upper() or name.endswith("_fts")
                if is_fts:
                    fts_tables.append({"name": name, "columns": [c["name"] for c in col_list]})
                else:
                    cnt_row = self._fetchone(f'SELECT COUNT(*) AS cnt FROM "{name}"')
                    tables.append({
                        "name": name,
                        "row_count": cnt_row["cnt"] if cnt_row else 0,
                        "columns": col_list,
                    })
            elif otype == "view":
                cols = self._fetchall(f'PRAGMA table_info("{name}")')
                views.append({
                    "name": name,
                    "columns": [c["name"] for c in cols],
                })

        return {
            "db_path": str(self.db_path),
            "meta": meta,
            "tables": tables,
            "fts_tables": fts_tables,
            "views": views,
            "recipes": SCHEMA_RECIPES,
        }

    # ------------------------------------------------------------------
    # 8. read_file (sandboxed read-only workspace reader)
    # ------------------------------------------------------------------
    def read_file(
        self,
        path: str,
        start_line: int = 1,
        max_lines: int = 120,
        max_bytes: int = 16000,
    ) -> dict[str, Any]:
        """Read a sandboxed UTF-8 text excerpt from inside the workspace root."""
        if not path or not path.strip():
            raise FileAccessError("File path is empty.")
        if "\x00" in path:
            raise FileAccessError("File path contains invalid NUL byte.")
        if start_line < 1:
            raise ValueError("start_line must be >= 1")
        if max_lines < 1:
            raise ValueError("max_lines must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")

        max_lines = min(max_lines, 300)
        max_bytes = min(max_bytes, 24000)

        root = self._workspace_root()
        raw_p = Path(path.strip()).expanduser()
        candidate = raw_p if raw_p.is_absolute() else (root / raw_p)
        try:
            resolved = candidate.resolve()
        except OSError as exc:
            raise FileAccessError(f"Could not resolve path '{path}': {exc}") from exc

        if not resolved.is_relative_to(root):
            raise FileAccessError(
                f"Access denied: '{path}' resolves outside workspace root '{root}'."
            )

        rel_path = resolved.relative_to(root).as_posix()
        denial = _is_sensitive_path(
            path.strip(),
            rel_path,
            extra_blocklist=self.config.read_blocklist,
        )
        if denial:
            raise FileAccessError(denial)

        if not resolved.exists():
            raise FileAccessError(f"File not found: '{rel_path}'.")
        if not resolved.is_file():
            raise FileAccessError(f"Path is not a regular file: '{rel_path}'.")

        try:
            file_size = resolved.stat().st_size
            with resolved.open("rb") as bin_fh:
                head = bin_fh.read(4096)
        except OSError as exc:
            raise FileAccessError(f"Could not read file '{rel_path}': {exc}") from exc

        if b"\x00" in head:
            raise FileAccessError(f"Access denied: '{rel_path}' appears to be a binary file.")

        selected: list[tuple[int, str]] = []
        bytes_used = 0
        total_lines = 0
        truncated = False
        truncated_reason: str | None = None
        end_target = start_line + max_lines - 1

        try:
            with resolved.open("r", encoding="utf-8", errors="replace") as fh:
                for line_no, raw_line in enumerate(fh, 1):
                    total_lines = line_no
                    if line_no < start_line:
                        continue
                    if line_no > end_target:
                        truncated = True
                        if truncated_reason is None:
                            truncated_reason = "max_lines"
                        continue
                    if truncated_reason == "max_bytes":
                        continue
                    line_text = raw_line.rstrip("\r\n")
                    line_bytes = len(line_text.encode("utf-8")) + 1
                    if selected and bytes_used + line_bytes > max_bytes:
                        truncated = True
                        truncated_reason = "max_bytes"
                        continue
                    if not selected and line_bytes > max_bytes:
                        # Trim single oversized line cleanly to max_bytes
                        clipped = line_text.encode("utf-8")[: max(1, max_bytes - 4)].decode(
                            "utf-8", errors="ignore"
                        ) + "…"
                        selected.append((line_no, clipped))
                        bytes_used += len(clipped.encode("utf-8"))
                        truncated = True
                        truncated_reason = "max_bytes"
                        continue
                    selected.append((line_no, line_text))
                    bytes_used += line_bytes
        except OSError as exc:
            raise FileAccessError(f"Could not read file '{rel_path}': {exc}") from exc

        end_line = selected[-1][0] if selected else min(start_line, total_lines)
        if end_line < total_lines and not truncated and selected:
            truncated = True
            truncated_reason = "max_lines"

        return {
            "path": rel_path,
            "start_line": start_line,
            "end_line": end_line,
            "total_lines": total_lines,
            "returned_lines": len(selected),
            "max_lines": max_lines,
            "max_bytes": max_bytes,
            "bytes_returned": bytes_used,
            "file_size_bytes": file_size,
            "truncated": truncated,
            "truncated_reason": truncated_reason,
            "lines": [{"line": ln, "text": txt} for ln, txt in selected],
            "content": "\n".join(f"{ln}: {txt}" for ln, txt in selected),
        }

    # ------------------------------------------------------------------
    # 9. recent (timeline + stack/status project query)
    # ------------------------------------------------------------------
    def recent(
        self,
        since: str | None = None,
        language: str | None = None,
        status: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        """List workspace projects by last_modified DESC and optional dated nodes matching 'since'."""
        if limit < 1:
            raise ValueError("limit must be >= 1")
        limit = min(limit, 100)

        since_iso: str | None = None
        since_month: str | None = None
        if since and since.strip():
            since_iso, since_month = _parse_since_date(since)

        clauses = ["project != '(external)'"]
        params: list[Any] = []
        if since_iso:
            clauses.append("COALESCE(last_modified, '') >= ?")
            params.append(since_iso)
        if language and language.strip():
            lang_pat = f"%{_escape_like(language.strip().lower())}%"
            clauses.append("LOWER(COALESCE(primary_languages, '')) LIKE ? ESCAPE '\\'")
            params.append(lang_pat)
        if status and status.strip():
            clauses.append("LOWER(COALESCE(status, '')) = LOWER(?)")
            params.append(status.strip())

        proj_rows = self._fetchall(
            f"""
            SELECT project, category, status, last_modified, node_count, ast_nodes,
                   semantic_nodes, edge_count, cross_project_edges, file_count,
                   primary_languages, summary
            FROM projects
            WHERE {' AND '.join(clauses)}
            ORDER BY COALESCE(last_modified, '') DESC, node_count DESC, project ASC
            LIMIT ?
            """,
            (*params, limit),
        )

        # Also surface dated workspace nodes when 'since' is provided
        dated_nodes: list[dict[str, Any]] = []
        if since_iso:
            allowed_projects: set[str] | None = None
            if (language and language.strip()) or (status and status.strip()):
                # Restrict dated nodes to projects matching language/status filters
                filter_clauses = ["project != '(external)'"]
                filter_params: list[Any] = []
                if language and language.strip():
                    filter_clauses.append("LOWER(COALESCE(primary_languages, '')) LIKE ? ESCAPE '\\'")
                    filter_params.append(f"%{_escape_like(language.strip().lower())}%")
                if status and status.strip():
                    filter_clauses.append("LOWER(COALESCE(status, '')) = LOWER(?)")
                    filter_params.append(status.strip())
                allowed_projects = {
                    r["project"]
                    for r in self._fetchall(
                        f"SELECT project FROM projects WHERE {' AND '.join(filter_clauses)}",
                        tuple(filter_params),
                    )
                }

            year_prefix = since_iso[:4]
            candidates = self._fetchall(
                """
                SELECT n.id, n.label, n.project, n.file_type, n.origin, n.degree,
                       n.source_file, n.rationale
                FROM nodes n
                WHERE n.project != '(external)'
                  AND (
                      COALESCE(n.source_file, '') LIKE ? ESCAPE '\\'
                      OR n.label LIKE ? ESCAPE '\\'
                  )
                ORDER BY CASE WHEN n.origin = 'semantic' THEN 0 ELSE 1 END ASC, n.degree DESC
                LIMIT 400
                """,
                (f"%{year_prefix}-%", f"%{year_prefix}-%"),
            )
            seen_files: set[tuple[str, str]] = set()
            scored_dated: list[tuple[tuple[int, str, int, int], dict[str, Any]]] = []
            for row in candidates:
                if allowed_projects is not None and row["project"] not in allowed_projects:
                    continue
                src = row.get("source_file") or ""
                lbl = row.get("label") or ""
                dates = _ISO_DATE_RE.findall(src) or _ISO_DATE_RE.findall(lbl)
                if not dates:
                    continue
                best_date = max(dates)
                if best_date < since_iso:
                    continue
                # Deduplicate multiple AST nodes from the exact same dated file
                key = (best_date, src or row["id"])
                if key in seen_files:
                    continue
                seen_files.add(key)
                exact_month_rank = 1 if (since_month and best_date.startswith(since_month)) else 0
                is_sem = 1 if (row.get("origin") or "").lower() == "semantic" else 0
                item = {
                    "date": best_date,
                    "id": row["id"],
                    "label": row["label"],
                    "project": row["project"],
                    "file_type": row["file_type"],
                    "origin": row["origin"],
                    "degree": row["degree"],
                    "source_file": src,
                    "rationale": _trim(row.get("rationale"), 180) if row.get("rationale") else "",
                }
                scored_dated.append(
                    ((exact_month_rank, best_date, is_sem, int(row.get("degree") or 0)), item)
                )
            scored_dated.sort(key=lambda pair: pair[0], reverse=True)
            dated_nodes = [item for _, item in scored_dated[: min(limit, 25)]]

        return {
            "filters": {
                "since": since,
                "since_normalized": since_iso,
                "language": language,
                "status": status,
                "limit": limit,
            },
            "projects": proj_rows,
            "dated_nodes": dated_nodes,
        }


# ======================================================================
# Markdown Rendering Helpers
# ======================================================================


def _md_cell(val: Any, max_len: int = 120) -> str:
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray, memoryview)):
        val = _sanitize_json_value(val)
    elif isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return "null"
    s = str(val).replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def _md_table(headers: list[str], rows: list[list[Any]], max_cell: int = 120) -> str:
    if not rows:
        return "_(none)_"
    lines = [
        "| " + " | ".join(_md_cell(h, max_cell) for h in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for r in rows:
        lines.append("| " + " | ".join(_md_cell(v, max_cell) for v in r) + " |")
    return "\n".join(lines)


def _trim(text: str | None, max_len: int = 220) -> str:
    if not text:
        return ""
    s = re.sub(r"\s+", " ", text).strip()
    return s if len(s) <= max_len else s[: max_len - 1].rstrip() + "…"


def _format_fact_bullet(
    item: dict[str, Any],
    max_fact_len: int = 200,
    include_project: bool = True,
    include_source: bool = True,
    compact_subject: int = 140,
) -> str:
    subj = _trim(item.get("subject") or "", compact_subject)
    fact = _strip_subject_echo(item.get("subject") or "", item.get("fact") or "")
    if max_fact_len and fact:
        fact = _trim(fact, max_fact_len)
    proj = f" [`{item['project']}`]" if include_project and item.get("project") else ""
    src_raw = item.get("source_file") or ""
    src = f" _(`{src_raw}`)_" if include_source and src_raw else ""
    if fact:
        return f"- **{subj}**{proj}: {fact}{src}"
    return f"- **{subj}**{proj}{src}"


def format_about_md(data: dict[str, Any]) -> str:
    meta = data.get("meta", {})
    staleness = data.get("staleness") or {}
    owner_name = meta.get("owner_name") or ""
    title = f"# {owner_name} — Workspace Brain Profile" if owner_name else "# Workspace Brain Profile"
    lines = [title, ""]

    if staleness.get("stale"):
        reason = staleness.get("reason") or "graph.json is newer than brain_graph.db."
        lines.append(
            f"> **Staleness Warning**: {reason} "
            f"(DB built `{staleness.get('db_built_at') or '?'}`, "
            f"graph.json mtime `{staleness.get('graph_mtime') or '?'}`)"
        )
        lines.append("")

    stats = (
        f"DB snapshot: `{meta.get('node_count', '?')}` nodes · "
        f"`{meta.get('edge_count', '?')}` edges · "
        f"`{meta.get('hyperedge_count', '?')}` hyperedges · "
        f"`{meta.get('community_count', '?')}` communities · "
        f"`{len(data.get('projects', []))}` workspace projects"
    )
    if meta.get("built_at"):
        stats += f" (built `{meta['built_at']}`)"
    lines.append(stats)
    lines.append("")

    def _emit_facts(title: str, items: list[dict[str, Any]], cap: int = 20, max_len: int = 105) -> None:
        lines.append(f"## {title}")
        if not items:
            lines.append("_(no grounded facts extracted)_")
            lines.append("")
            return
        for item in items[:cap]:
            lines.append(
                _format_fact_bullet(
                    item,
                    max_fact_len=max_len,
                    include_source=False,
                    compact_subject=68,
                )
            )
        if len(items) > cap:
            lines.append(f"- _…and {len(items) - cap} more (use `sql` or JSON output for full list)_")
        lines.append("")

    _emit_facts("Identity", data.get("identity", []), cap=18, max_len=85)
    _emit_facts("Career History", data.get("career", []), cap=18, max_len=95)

    saved_memories = data.get("saved_memories") or []
    if saved_memories:
        lines.append(f"## Saved Memories ({len(saved_memories)})")
        for m in saved_memories[:15]:
            subj = f"**{m['subject']}**: " if m.get("subject") else ""
            proj = f" [`{m['project']}`]" if m.get("project") else ""
            cat = m.get("category") or "fact"
            lines.append(f"- `[{cat}]` {subj}{_trim(m.get('content'), 120)}{proj}")
        if len(saved_memories) > 15:
            lines.append(f"- _…and {len(saved_memories) - 15} more saved memories_")
        lines.append("")

    lines.append("## Top Projects")
    projs = data.get("projects", [])
    proj_rows = [
        [
            p.get("project", ""),
            p.get("status", ""),
            p.get("node_count", 0),
            p.get("cross_project_edges", 0),
            _trim(p.get("primary_languages"), 24),
            _trim(p.get("summary"), 48),
        ]
        for p in projs[:16]
    ]
    lines.append(
        _md_table(
            ["Project", "Status", "Nodes", "Cross", "Languages", "Summary"],
            proj_rows,
            max_cell=52,
        )
    )
    if len(projs) > 16:
        lines.append(f"\n_Showing top 16 of {len(projs)} projects._")
    lines.append("")

    _emit_facts("Family & Brand Ecosystem", data.get("family_brand", []), cap=15, max_len=80)

    lines.append(
        f"## Top Cross-Project Hubs ({data.get('cross_project_link_count', 0)} cross-project links)"
    )
    hubs = data.get("top_cross_project_hubs", [])
    hub_rows = [
        [
            _trim(h["label"], 48),
            h["project"],
            h["cross_project_degree"],
            h["degree"],
            _trim(h.get("community_label", ""), 34),
        ]
        for h in hubs[:8]
    ]
    lines.append(
        _md_table(
            ["Node", "Project", "Cross", "Deg", "Community"],
            hub_rows,
            max_cell=50,
        )
    )
    lines.append("")

    # Never drop security risks: risks are priority-sorted and emitted up to 40
    _emit_facts(
        "Open Risks & Contradictions",
        data.get("open_risks_and_contradictions", []),
        cap=40,
        max_len=100,
    )
    return "\n".join(lines).rstrip() + "\n"


def format_search_md(data: dict[str, Any]) -> str:
    q = data.get("query", "")
    filt = data.get("filters", {})
    strat = data.get("match_strategy", {})
    lines = [f'# Search: "{q}"', ""]
    meta_bits = [f"limit={filt.get('limit')}"]
    if filt.get("project"):
        meta_bits.append(f"project=`{filt['project']}`")
    if filt.get("file_type"):
        meta_bits.append(f"type=`{filt['file_type']}`")
    meta_bits.append(f"strategy=facts:{strat.get('facts')}, nodes:{strat.get('nodes')}")
    lines.append(" · ".join(meta_bits))
    lines.append("")

    memories = data.get("memories") or []
    if memories:
        lines.append(f"## Matching Saved Memories ({len(memories)})")
        for m in memories:
            subj = f"**{m['subject']}**: " if m.get("subject") else ""
            proj = f" [`{m['project']}`]" if m.get("project") else ""
            lines.append(
                f"- `[{m.get('id', '')}]` **[{m.get('category', 'fact')}]** {subj}{m.get('content', '')}{proj}"
            )
        lines.append("")

    facts = data.get("facts", [])
    lines.append(f"## Matching Profile Facts ({len(facts)})")
    if not facts:
        lines.append("_(no matching profile facts)_")
    else:
        for f in facts:
            proj = f" [`{f['project']}`]" if f.get("project") else ""
            src = f" _(`{f['source_file']}`)_" if f.get("source_file") else ""
            body = _strip_subject_echo(f.get("subject") or "", f.get("fact") or "")
            if body:
                lines.append(f"- **[{f['category']}] {f['subject']}**{proj}: {body}{src}")
            else:
                lines.append(f"- **[{f['category']}] {f['subject']}**{proj}{src}")
    lines.append("")

    nodes = data.get("nodes", [])
    lines.append(f"## Matching Graph Nodes ({len(nodes)})")
    if not nodes:
        lines.append("_(no matching nodes)_")
    else:
        for idx, n in enumerate(nodes, 1):
            comm = f" · community: _{n['community_label']}_" if n.get("community_label") else ""
            lines.append(f"### {idx}. {n['label']} (`{n['id']}`)")
            lines.append(
                f"- **Project**: `{n['project']}` · **Type**: `{n.get('file_type') or 'unknown'}` · "
                f"**Origin**: `{n.get('origin') or 'unknown'}` · "
                f"**Degree**: {n.get('degree', 0)} (cross: {n.get('cross_project_degree', 0)}){comm}"
            )
            if n.get("source_file"):
                loc = f" ({n['source_location']})" if n.get("source_location") else ""
                lines.append(f"- **Source**: `{n['source_file']}`{loc}")
            if n.get("rationale"):
                lines.append(f"- **Rationale**: {_trim(n['rationale'], 280)}")
            nbs = n.get("top_neighbors") or []
            if nbs:
                nb_parts = [
                    f"{nb['direction']} *{nb['relation']}* `{nb['neighbor_label']}` (`{nb['neighbor_project']}`)"
                    for nb in nbs
                ]
                lines.append("- **Top neighbors**: " + "; ".join(nb_parts))
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_project_md(data: dict[str, Any]) -> str:
    if not data.get("found"):
        avail = ", ".join(f"`{p}`" for p in data.get("available_projects", []))
        return f"## Project Not Found\n\n{data.get('error')}\n\nAvailable projects: {avail}\n"

    p = data["project"]
    lines = [f"# Project: {p['project']}", ""]
    if data.get("other_matches"):
        others = ", ".join(f"`{m}`" for m in data["other_matches"])
        lines.append(f"_Other close project matches: {others}_")
        lines.append("")

    lines.append(
        f"- **Category**: `{p.get('category') or 'unknown'}` · **Status**: `{p.get('status') or 'unknown'}` · "
        f"**Git**: {'yes' if p.get('has_git') else 'no'} · **Last modified**: `{p.get('last_modified') or 'n/a'}`"
    )
    lines.append(
        f"- **Graph footprint**: `{p.get('node_count', 0)}` nodes (`{p.get('ast_nodes', 0)}` AST, "
        f"`{p.get('semantic_nodes', 0)}` semantic) · `{p.get('edge_count', 0)}` edges · "
        f"`{p.get('cross_project_edges', 0)}` cross-project edges · `{p.get('file_count', 0)}` files"
    )
    if p.get("primary_languages"):
        lines.append(f"- **Languages**: {p['primary_languages']}")
    if p.get("summary"):
        lines.append(f"- **Summary**: {p['summary']}")
    lines.append("")

    if data.get("facts"):
        lines.append(f"## Grounded Facts ({len(data['facts'])})")
        for f in data["facts"][:20]:
            src = f" _(`{f['source_file']}`)_" if f.get("source_file") else ""
            body = _strip_subject_echo(f.get("subject") or "", f.get("fact") or "")
            if body:
                lines.append(f"- **[{f['category']}] {f['subject']}**: {_trim(body, 220)}{src}")
            else:
                lines.append(f"- **[{f['category']}] {f['subject']}**{src}")
        if len(data["facts"]) > 20:
            lines.append(f"- _…and {len(data['facts']) - 20} more facts_")
        lines.append("")

    lines.append("## Top 10 God Nodes")
    god_rows = [
        [
            n["label"],
            n["id"],
            n.get("file_type", ""),
            n.get("degree", 0),
            n.get("cross_project_degree", 0),
            n.get("community_label", ""),
            n.get("source_file", ""),
        ]
        for n in data.get("top_god_nodes", [])
    ]
    lines.append(
        _md_table(
            ["Label", "ID", "Type", "Deg", "Cross", "Community", "Source"],
            god_rows,
            max_cell=65,
        )
    )
    lines.append("")

    comms = data.get("top_communities", [])
    if comms:
        lines.append(f"## Top Communities ({len(comms)})")
        c_rows = [
            [c.get("label", ""), c.get("community_id", ""), c.get("project_nodes", 0), c.get("total_nodes", 0)]
            for c in comms
        ]
        lines.append(_md_table(["Community", "ID", "In-Proj Nodes", "Total Nodes"], c_rows, max_cell=75))
        lines.append("")

    concepts = data.get("semantic_concepts", [])
    lines.append(f"## Semantic Concepts & Rationales ({len(concepts)})")
    if not concepts:
        lines.append("_(no semantic rationales recorded for this project)_")
    else:
        for c in concepts[:15]:
            src = f" _(`{c['source_file']}`)_" if c.get("source_file") else ""
            lines.append(f"- **{c['label']}** (deg {c['degree']}): {_trim(c.get('rationale'), 220)}{src}")
    lines.append("")

    hypers = data.get("hyperedges", [])
    lines.append(f"## Hyperedges ({len(hypers)})")
    if not hypers:
        lines.append("_(none)_")
    else:
        h_rows = [
            [
                h["label"],
                h.get("relation", ""),
                f"{h['project_member_count']}/{h['node_count']}",
                h.get("confidence", ""),
                h.get("source_file", ""),
            ]
            for h in hypers
        ]
        lines.append(_md_table(["Hyperedge", "Relation", "In-Proj/Total", "Confidence", "Source"], h_rows, 70))
    lines.append("")

    links = data.get("cross_project_links", [])
    total_links = data.get("total_cross_project_links", len(links))
    lines.append(f"## Cross-Project Links ({len(links)} of {total_links} shown)")
    if data.get("linked_projects"):
        lp = ", ".join(f"`{x['project']}` ({x['edge_count']})" for x in data["linked_projects"])
        lines.append(f"Connected projects: {lp}")
        lines.append("")
    if not links:
        lines.append("_(no non-external cross-project links)_")
    else:
        l_rows = [
            [
                f"{l['source_label']} ({l['source_project']})",
                l.get("relation", ""),
                f"{l['target_label']} ({l['target_project']})",
                l.get("confidence", ""),
                l.get("source_file", ""),
            ]
            for l in links
        ]
        lines.append(_md_table(["Source", "Relation", "Target", "Confidence", "Source File"], l_rows, 65))
    lines.append("")

    risks = data.get("risks_and_contradictions", [])
    lines.append(f"## Risks & Contradictions ({len(risks)})")
    if not risks:
        lines.append("_(none recorded for this project)_")
    else:
        for r in risks:
            src = f" _(`{r['source_file']}`)_" if r.get("source_file") else ""
            body = _strip_subject_echo(r.get("subject") or "", r.get("fact") or "")
            if body:
                lines.append(f"- **{r['subject']}**: {body}{src}")
            else:
                lines.append(f"- **{r['subject']}**{src}")
    return "\n".join(lines).rstrip() + "\n"


def format_neighbors_md(data: dict[str, Any]) -> str:
    if not data.get("found"):
        return f"## Node Not Found\n\n{data.get('error')}\n"

    root = data["root"]
    lines = [
        f"# Neighbors of {root['label']} (`{root['id']}`)",
        "",
        f"- **Project**: `{root['project']}` · **Type**: `{root.get('file_type') or 'unknown'}` · "
        f"**Degree**: {root.get('degree', 0)} (cross: {root.get('cross_project_degree', 0)})",
    ]
    if root.get("community_label"):
        lines.append(f"- **Community**: {root['community_label']}")
    if root.get("source_file"):
        lines.append(f"- **Source**: `{root['source_file']}`")
    if root.get("rationale"):
        lines.append(f"- **Rationale**: {_trim(root['rationale'], 280)}")
    if data.get("alternate_matches"):
        alts = ", ".join(f"`{a['label']}` ({a['project']})" for a in data["alternate_matches"])
        lines.append(f"- **Other matches for query**: {alts}")
    lines.append(
        f"- **Traversal**: depth={data['depth']} · showing {len(data['neighbors'])} "
        f"(depth-1 found: {data['total_depth1_found']}, depth-2 found: {data['total_depth2_found']})"
    )
    lines.append("")

    rows = [
        [
            nb["depth"],
            f"{nb['direction']} {nb.get('relation') or ''}",
            nb["label"],
            nb["project"],
            nb.get("confidence", ""),
            nb["via_label"] if nb["depth"] > 1 else "—",
            nb.get("edge_source_file") or nb.get("node_source_file") or "",
        ]
        for nb in data.get("neighbors", [])
    ]
    lines.append(
        _md_table(
            ["Hop", "Relation", "Neighbor", "Project", "Confidence", "Via", "Source File"],
            rows,
            max_cell=60,
        )
    )
    return "\n".join(lines).rstrip() + "\n"


def _format_endpoint_md(ep: dict[str, Any]) -> str:
    kind = ep.get("kind")
    if kind == "project":
        return f"project `{ep['project']}` ({ep.get('node_count', 0)} nodes)"
    if kind == "node":
        return f"**{ep['label']}** (`{ep['id']}`, project `{ep['project']}`)"
    return f"`{ep.get('query', '')}`"


def format_path_md(data: dict[str, Any]) -> str:
    if not data.get("found"):
        lines = ["# Shortest Path — Not Found", ""]
        if data.get("error"):
            lines.append(data["error"])
        else:
            lines.append(f"- **From**: {_format_endpoint_md(data.get('from_resolved', {}))}")
            lines.append(f"- **To**: {_format_endpoint_md(data.get('to_resolved', {}))}")
            lines.append(f"- **Result**: {data.get('message', 'No path found.')}")
        return "\n".join(lines).rstrip() + "\n"

    hops = data["hops"]
    nodes = data.get("nodes", [])
    edges = data.get("edges", [])
    lines = [
        f"# Shortest Path ({hops} hop{'s' if hops != 1 else ''})",
        "",
        f"- **From**: {_format_endpoint_md(data['from_resolved'])}",
        f"- **To**: {_format_endpoint_md(data['to_resolved'])}",
        f"- **External nodes allowed**: {'yes' if data.get('include_external') else 'no'}",
        "",
    ]

    if hops == 0 and nodes:
        n = nodes[0]
        lines.append(f"Endpoints coincide at **{n['label']}** (`{n['id']}`, project `{n['project']}`).")
        return "\n".join(lines).rstrip() + "\n"

    lines.append("## Hop-by-Hop Chain")
    for idx, e in enumerate(edges, 1):
        cross = " **[CROSS-PROJECT]**" if e.get("is_cross_project") else ""
        src = f" _(edge source: `{e['source_file']}`)_" if e.get("source_file") else ""
        conf = f" [{e['confidence']}]" if e.get("confidence") else ""
        lines.append(
            f"{idx}. **{e['from_label']}** (`{e['from_project']}`) "
            f"`{e['direction']} {e.get('relation') or 'relates_to'}{conf}` "
            f"**{e['to_label']}** (`{e['to_project']}`){cross}{src}"
        )
    lines.append("")

    lines.append("## Nodes Along Path")
    node_rows = [
        [i, n["label"], n["id"], n["project"], n.get("file_type", ""), n.get("source_file", "")]
        for i, n in enumerate(nodes)
    ]
    lines.append(_md_table(["#", "Label", "ID", "Project", "Type", "Source File"], node_rows, 65))
    return "\n".join(lines).rstrip() + "\n"


def format_sql_md(data: dict[str, Any]) -> str:
    cols = data.get("columns", [])
    rows = data.get("rows", [])
    lines = [
        f"Query returned **{data['row_count']}** row(s)"
        + (f" _(truncated at limit={data['limit']})_" if data.get("truncated") else "")
        + ".",
        "",
    ]
    if not cols:
        lines.append("_(no columns returned)_")
    else:
        matrix = [[r.get(c) for c in cols] for r in rows]
        lines.append(_md_table(cols, matrix, max_cell=120))
    return "\n".join(lines).rstrip() + "\n"


def format_schema_md(data: dict[str, Any]) -> str:
    meta = data.get("meta", {})
    lines = [
        "# Brain Graph SQLite Schema Reference",
        "",
        f"- **DB**: `{data['db_path']}`",
        f"- **Counts**: {meta.get('node_count', '?')} nodes · {meta.get('edge_count', '?')} edges · "
        f"{meta.get('hyperedge_count', '?')} hyperedges · {meta.get('community_count', '?')} communities · "
        f"{meta.get('project_count', '?')} projects",
        "",
        "## Tables",
    ]
    for t in data.get("tables", []):
        col_str = ", ".join(
            f"{c['name']}{' (PK)' if c['pk'] else ''}" for c in t["columns"]
        )
        lines.append(f"- **`{t['name']}`** ({t['row_count']} rows): {col_str}")
    lines.append("")

    lines.append("## FTS5 Full-Text Tables (porter + unicode61)")
    for f in data.get("fts_tables", []):
        lines.append(f"- **`{f['name']}`**: {', '.join(f['columns'])}")
    lines.append(
        "- _Tip_: quote tokens in `MATCH` (e.g. `'\"atlas\" \"report\"'`) and sort with `ORDER BY bm25(nodes_fts) ASC`."
    )
    lines.append("")

    lines.append("## LLM-Friendly Views")
    for v in data.get("views", []):
        lines.append(f"- **`{v['name']}`**: {', '.join(v['columns'])}")
    lines.append("")

    lines.append("## High-Value SQL Recipes")
    for idx, rec in enumerate(data.get("recipes", []), 1):
        lines.append(f"{idx}. **{rec['name']}** — {rec['description']}")
        lines.append("```sql")
        lines.append(rec["sql"])
        lines.append("```")
    return "\n".join(lines).rstrip() + "\n"


def format_read_md(data: dict[str, Any]) -> str:
    rel_path = data.get("path", "")
    start_line = data.get("start_line", 1)
    end_line = data.get("end_line", start_line)
    total_lines = data.get("total_lines", 0)
    bytes_ret = data.get("bytes_returned", 0)
    truncated = data.get("truncated", False)
    ext = Path(rel_path).suffix.lower()
    lang = _EXT_LANG_MAP.get(ext, "")

    lines = [f"# File: `{rel_path}`", ""]
    meta_str = f"Lines `{start_line}`–`{end_line}` of `{total_lines}` (`{bytes_ret}` bytes)"
    if truncated:
        reason = data.get("truncated_reason") or "limit"
        meta_str += f" · _truncated ({reason}); continue with `start_line={end_line + 1}`_"
    lines.append(meta_str)
    lines.append("")

    file_lines = data.get("lines", [])
    if not file_lines:
        lines.append("_(no lines in requested range)_")
        return "\n".join(lines).rstrip() + "\n"

    # Use 4-backtick fence if content contains triple backticks (e.g. markdown files)
    fence = "````" if any("```" in entry.get("text", "") for entry in file_lines) else "```"
    lines.append(f"{fence}{lang}")
    for entry in file_lines:
        lines.append(f"{entry['line']:4d} | {entry['text']}")
    lines.append(fence)
    return "\n".join(lines).rstrip() + "\n"


def format_recent_md(data: dict[str, Any]) -> str:
    filt = data.get("filters", {})
    lines = ["# Recent Workspace Activity", ""]
    bits: list[str] = []
    if filt.get("since"):
        norm = filt.get("since_normalized")
        bits.append(f"since=`{filt['since']}`" + (f" (`{norm}`)" if norm and norm != filt["since"] else ""))
    if filt.get("language"):
        bits.append(f"language=`{filt['language']}`")
    if filt.get("status"):
        bits.append(f"status=`{filt['status']}`")
    bits.append(f"limit={filt.get('limit', 15)}")
    lines.append(" · ".join(bits))
    lines.append("")

    projs = data.get("projects", [])
    lines.append(f"## Projects ({len(projs)})")
    if not projs:
        lines.append("_(no matching projects)_")
    else:
        rows = [
            [
                p.get("project", ""),
                (p.get("last_modified") or "n/a")[:10],
                p.get("status", ""),
                p.get("node_count", 0),
                _trim(p.get("primary_languages"), 45),
                _trim(p.get("summary"), 75),
            ]
            for p in projs
        ]
        lines.append(
            _md_table(
                ["Project", "Last Modified", "Status", "Nodes", "Languages", "Summary"],
                rows,
                max_cell=80,
            )
        )
    lines.append("")

    dated = data.get("dated_nodes", [])
    if dated:
        lines.append(f"## Dated Workspace Notes & Artifacts ({len(dated)})")
        d_rows = [
            [
                d.get("date", ""),
                d.get("project", ""),
                d.get("label", ""),
                d.get("file_type", ""),
                d.get("source_file", ""),
            ]
            for d in dated
        ]
        lines.append(_md_table(["Date", "Project", "Label", "Type", "Source File"], d_rows, max_cell=75))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ======================================================================
# CLI Entrypoint
# ======================================================================


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help=f"Path to brain_graph.db (default: ${ENV_DB_VAR} or <workspace>/graphify-out/brain_graph.db)",
    )
    common.add_argument(
        "--format",
        choices=("md", "json"),
        default=argparse.SUPPRESS,
        help="Output format: md (default) or json",
    )

    parser = argparse.ArgumentParser(
        prog="brain-graph query",
        description="Read-only query CLI for the Graphify SQLite knowledge base.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help=f"Path to brain_graph.db (default: ${ENV_DB_VAR} or <workspace>/graphify-out/brain_graph.db)",
    )
    parser.add_argument(
        "--format",
        choices=("md", "json"),
        default="md",
        help="Output format: md (default) or json",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("about", parents=[common], help="Crisp profile of workspace owner, career, projects, hubs & risks")

    p_search = sub.add_parser("search", parents=[common], help="Weighted FTS5 BM25 search across facts, nodes & memories")
    p_search.add_argument("query", help="Search query string")
    p_search.add_argument("--limit", type=int, default=15, help="Max node hits (1..100, default: 15)")
    p_search.add_argument("--project", default=None, help="Filter to a specific project")
    p_search.add_argument("--type", dest="file_type", default=None, help="Filter by nodes.file_type")

    p_proj = sub.add_parser("project", parents=[common], help="Case-insensitive fuzzy project deep dive")
    p_proj.add_argument("name", help="Project name (exact or fuzzy)")

    p_nb = sub.add_parser("neighbors", parents=[common], help="1- or 2-hop BFS neighborhood around a node")
    p_nb.add_argument("id_or_label", help="Exact node ID, project name, or label/search term")
    p_nb.add_argument("--depth", type=int, choices=(1, 2), default=1, help="BFS depth: 1 or 2 (default: 1)")
    p_nb.add_argument("--limit", type=int, default=30, help="Max neighbors returned (default: 30)")

    p_path = sub.add_parser("path", parents=[common], help="Shortest BFS path between two nodes or projects")
    p_path.add_argument("src", help="Start node ID, label, or project name")
    p_path.add_argument("dst", help="Destination node ID, label, or project name")
    p_path.add_argument("--max-depth", type=int, default=6, help="Max hops (default: 6)")
    p_path.add_argument(
        "--include-external",
        action="store_true",
        help="Allow traversing through (external) library nodes",
    )

    p_sql = sub.add_parser("sql", parents=[common], help="Strict read-only SQL runner (SELECT/WITH/EXPLAIN)")
    p_sql.add_argument("query", help="Read-only SQL statement")
    p_sql.add_argument("--limit", type=int, default=100, help="Max rows returned (default: 100)")

    sub.add_parser("schema", parents=[common], help="Compact LLM prompt reference of tables, views & SQL recipes")

    p_read = sub.add_parser("read", parents=[common], help="Sandboxed read-only workspace file excerpt reader")
    p_read.add_argument("path", help="Workspace-relative or in-workspace file path")
    p_read.add_argument("--start-line", type=int, default=1, help="1-based start line (default: 1)")
    p_read.add_argument("--max-lines", type=int, default=120, help="Max lines to return (default: 120, max: 300)")

    p_recent = sub.add_parser("recent", parents=[common], help="Recent projects & dated artifacts by date/language/status")
    p_recent.add_argument("--since", default=None, help="Filter by date: YYYY-MM-DD, YYYY-MM, or 'Month YYYY'")
    p_recent.add_argument("--language", default=None, help="Filter by primary language substring (case-insensitive)")
    p_recent.add_argument("--status", default=None, help="Filter by project status (e.g. active, superseded)")
    p_recent.add_argument("--limit", type=int, default=15, help="Max projects returned (default: 15)")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    fmt: str = getattr(args, "format", "md")
    db_path: str | None = getattr(args, "db", None)
    exit_code = 0

    try:
        with BrainGraphDB(db_path=db_path) as db:
            cmd = args.command
            if cmd == "about":
                result = db.about()
                md_out = format_about_md(result)
            elif cmd == "search":
                result = db.search(
                    args.query,
                    limit=args.limit,
                    project=args.project,
                    file_type=args.file_type,
                )
                md_out = format_search_md(result)
            elif cmd == "project":
                result = db.project(args.name)
                md_out = format_project_md(result)
                if not result.get("found"):
                    exit_code = 1
            elif cmd == "neighbors":
                result = db.neighbors(args.id_or_label, depth=args.depth, limit=args.limit)
                md_out = format_neighbors_md(result)
                if not result.get("found"):
                    exit_code = 1
            elif cmd == "path":
                result = db.path(
                    args.src,
                    args.dst,
                    max_depth=args.max_depth,
                    include_external=args.include_external,
                )
                md_out = format_path_md(result)
                if not result.get("found"):
                    exit_code = 1
            elif cmd == "sql":
                result = db.sql(args.query, limit=args.limit)
                md_out = format_sql_md(result)
            elif cmd == "schema":
                result = db.schema()
                md_out = format_schema_md(result)
            elif cmd == "read":
                result = db.read_file(
                    args.path,
                    start_line=args.start_line,
                    max_lines=args.max_lines,
                )
                md_out = format_read_md(result)
            elif cmd == "recent":
                result = db.recent(
                    since=args.since,
                    language=args.language,
                    status=args.status,
                    limit=args.limit,
                )
                md_out = format_recent_md(result)
            else:
                parser.error(f"Unknown command: {cmd}")
                return 2
    except (
        FileNotFoundError,
        FileAccessError,
        QueryTimeoutError,
        ReadOnlySQLError,
        ValueError,
        sqlite3.Error,
    ) as exc:
        if fmt == "json":
            print(safe_json_dumps({"error": str(exc), "error_type": type(exc).__name__}, indent=2))
        else:
            print(f"Error ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1

    if fmt == "json":
        print(safe_json_dumps(result, indent=2, ensure_ascii=False))
    else:
        sys.stdout.write(md_out)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
