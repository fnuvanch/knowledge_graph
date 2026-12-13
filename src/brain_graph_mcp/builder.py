"""Compile Graphify graph.json + workspace metadata into SQLite + FTS5 (brain_graph.db)."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import BrainGraphConfig, resolve_config

SCHEMA_VERSION = "1.1.0"

SKIP_WALK_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".next",
        ".venv",
        "venv",
        "build",
        "dist",
        "target",
        "graphify-out",
        "__pycache__",
        ".pytest_cache",
        ".dart_tool",
        ".expo",
        ".gradle",
    }
)

KNOWN_NODE_KEYS = {
    "id",
    "label",
    "file_type",
    "_origin",
    "source_file",
    "source_location",
    "community",
    "community_name",
    "norm_label",
    "rationale",
    "author",
    "contributor",
    "source_url",
    "captured_at",
}

EXT_TO_LANGUAGE = {
    ".py": "Python",
    ".ts": "TypeScript",
    ".tsx": "TypeScript (TSX)",
    ".js": "JavaScript",
    ".jsx": "JavaScript (JSX)",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".rs": "Rust",
    ".dart": "Dart",
    ".swift": "Swift",
    ".kt": "Kotlin",
    ".java": "Java",
    ".c": "C",
    ".cpp": "C++",
    ".h": "C/C++",
    ".cs": "C#",
    ".go": "Go",
    ".rb": "Ruby",
    ".astro": "Astro",
    ".html": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".sql": "SQL",
    ".sh": "Shell",
    ".md": "Markdown",
    ".json": "JSON",
    ".toml": "TOML",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".sc": "Scala",
    ".svg": "SVG",
    ".pdf": "PDF",
    ".xlsx": "Excel",
}

CODE_EXTENSIONS = {
    ".py",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".rs",
    ".dart",
    ".swift",
    ".kt",
    ".java",
    ".c",
    ".cpp",
    ".h",
    ".cs",
    ".go",
    ".rb",
    ".astro",
    ".html",
    ".css",
    ".scss",
    ".sql",
    ".sh",
    ".sc",
}

DOC_EXTENSIONS = {".md", ".pdf", ".xlsx"}

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE projects (
    project TEXT PRIMARY KEY,
    category TEXT,
    summary TEXT,
    status TEXT,
    node_count INTEGER,
    ast_nodes INTEGER,
    semantic_nodes INTEGER,
    edge_count INTEGER,
    cross_project_edges INTEGER,
    file_count INTEGER,
    last_modified TEXT,
    has_git INTEGER,
    primary_languages TEXT
);

CREATE TABLE communities (
    community_id INTEGER PRIMARY KEY,
    label TEXT NOT NULL,
    node_count INTEGER NOT NULL,
    primary_project TEXT,
    top_nodes_json TEXT
);

CREATE TABLE nodes (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    project TEXT NOT NULL,
    file_type TEXT,
    origin TEXT,
    source_file TEXT,
    source_location TEXT,
    community_id INTEGER REFERENCES communities(community_id),
    degree INTEGER DEFAULT 0,
    cross_project_degree INTEGER DEFAULT 0,
    rationale TEXT,
    author TEXT,
    contributor TEXT,
    source_url TEXT,
    captured_at TEXT,
    extra_json TEXT
);

CREATE TABLE edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id TEXT NOT NULL REFERENCES nodes(id),
    target_id TEXT NOT NULL REFERENCES nodes(id),
    relation TEXT,
    confidence TEXT,
    confidence_score REAL,
    weight REAL,
    source_file TEXT,
    source_location TEXT,
    is_cross_project INTEGER NOT NULL DEFAULT 0,
    source_project TEXT,
    target_project TEXT
);

CREATE TABLE hyperedges (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    relation TEXT,
    confidence TEXT,
    confidence_score REAL,
    source_file TEXT,
    node_count INTEGER
);

CREATE TABLE hyperedge_members (
    hyperedge_id TEXT NOT NULL REFERENCES hyperedges(id),
    node_id TEXT NOT NULL REFERENCES nodes(id),
    PRIMARY KEY (hyperedge_id, node_id)
);

CREATE TABLE profile_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    subject TEXT NOT NULL,
    fact TEXT NOT NULL,
    project TEXT,
    source_file TEXT,
    node_id TEXT REFERENCES nodes(id),
    confidence TEXT
);

CREATE VIRTUAL TABLE nodes_fts USING fts5(
    id UNINDEXED,
    label,
    label_tokens,
    project,
    file_type,
    source_file,
    rationale,
    community_label,
    tokenize='porter unicode61'
);

CREATE VIRTUAL TABLE facts_fts USING fts5(
    fact_id UNINDEXED,
    category,
    subject,
    fact,
    fact_tokens,
    project,
    tokenize='porter unicode61'
);
"""

INDEXES_AND_VIEWS_SQL = """
CREATE INDEX idx_nodes_project ON nodes(project);
CREATE INDEX idx_nodes_community_id ON nodes(community_id);
CREATE INDEX idx_nodes_file_type ON nodes(file_type);
CREATE INDEX idx_nodes_degree_desc ON nodes(degree DESC);
CREATE INDEX idx_edges_source_id ON edges(source_id);
CREATE INDEX idx_edges_target_id ON edges(target_id);
CREATE INDEX idx_edges_is_cross_project ON edges(is_cross_project);
CREATE INDEX idx_edges_project_pair ON edges(source_project, target_project);
CREATE INDEX idx_profile_facts_category ON profile_facts(category);
CREATE INDEX idx_profile_facts_project ON profile_facts(project);
CREATE INDEX idx_hyperedge_members_node_id ON hyperedge_members(node_id);

CREATE VIEW v_project_summary AS
SELECT
    project,
    category,
    summary,
    status,
    node_count,
    ast_nodes,
    semantic_nodes,
    edge_count,
    cross_project_edges,
    file_count,
    last_modified,
    has_git,
    primary_languages
FROM projects
WHERE project != '(external)'
ORDER BY node_count DESC, project ASC;

CREATE VIEW v_god_nodes AS
SELECT
    n.id,
    n.label,
    n.project,
    n.file_type,
    n.origin,
    n.source_file,
    n.community_id,
    c.label AS community_label,
    n.degree,
    n.cross_project_degree,
    n.rationale
FROM nodes n
LEFT JOIN communities c ON c.community_id = n.community_id
ORDER BY n.degree DESC, n.cross_project_degree DESC, n.id ASC;

CREATE VIEW v_cross_project_links AS
SELECT
    e.id AS edge_id,
    e.source_id,
    sn.label AS source_label,
    e.source_project,
    e.relation,
    e.target_id,
    tn.label AS target_label,
    e.target_project,
    e.confidence,
    e.confidence_score,
    e.source_file
FROM edges e
JOIN nodes sn ON sn.id = e.source_id
JOIN nodes tn ON tn.id = e.target_id
WHERE e.is_cross_project = 1
  AND e.source_project != '(external)'
  AND e.target_project != '(external)'
ORDER BY e.confidence_score DESC, e.id ASC;

CREATE VIEW v_about_me AS
SELECT
    id,
    category,
    subject,
    fact,
    project,
    source_file,
    node_id,
    confidence
FROM profile_facts
WHERE category IN ('identity', 'career', 'family_brand', 'project')
ORDER BY
    CASE category
        WHEN 'identity' THEN 1
        WHEN 'career' THEN 2
        WHEN 'family_brand' THEN 3
        WHEN 'project' THEN 4
        ELSE 5
    END,
    id ASC;

CREATE VIEW v_open_risks_and_contradictions AS
SELECT
    id,
    category,
    subject,
    fact,
    project,
    source_file,
    node_id,
    confidence
FROM profile_facts
WHERE category = 'risk_or_contradiction'
ORDER BY project ASC, id ASC;

CREATE VIEW v_node_neighborhood AS
SELECT
    e.source_id,
    sn.label AS source_label,
    e.source_project,
    e.relation,
    e.target_id,
    tn.label AS target_label,
    e.target_project,
    e.confidence,
    e.confidence_score,
    e.source_file,
    e.is_cross_project
FROM edges e
JOIN nodes sn ON sn.id = e.source_id
JOIN nodes tn ON tn.id = e.target_id;
"""


def iso_from_mtime(mtime: float | None) -> str | None:
    if mtime is None:
        return None
    try:
        return datetime.fromtimestamp(float(mtime), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, ValueError, OverflowError):
        return None


def discover_workspace_entries(root_path: Path) -> tuple[set[str], set[str]]:
    """Return (top_level_dirs, root_files) excluding dotfiles and graphify-out."""
    top_dirs: set[str] = set()
    root_files: set[str] = set()
    if root_path.exists() and root_path.is_dir():
        for entry in root_path.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                if entry.name != "graphify-out":
                    top_dirs.add(entry.name)
            elif entry.is_file():
                root_files.add(entry.name)
    return top_dirs, root_files


def normalize_source_file(raw_sf: Any, root_path: Path) -> str | None:
    if raw_sf is None:
        return None
    sf = str(raw_sf).strip()
    if not sf:
        return None
    sf = sf.replace("\\", "/")
    root_prefix = root_path.as_posix().rstrip("/") + "/"
    if sf.startswith(root_prefix):
        sf = sf[len(root_prefix):]
    if sf.startswith("./"):
        sf = sf[2:]
    return sf or None


def derive_project(
    source_file: str | None,
    top_dirs: set[str],
    root_files: set[str],
) -> str:
    """Map a node's source_file cleanly to a top-level dir, '(root)', or '(external)'."""
    if not source_file:
        return "(external)"
    if "/" not in source_file:
        if ":" in source_file:
            return "(external)"
        if source_file in top_dirs:
            return source_file
        if source_file in root_files or "." in source_file:
            return "(root)"
        return "(external)"
    first = source_file.split("/", 1)[0]
    if ":" in first:
        return "(external)"
    return first


def detect_has_git(root_path: Path, project: str) -> int:
    if project in ("(root)", "(external)"):
        return 1 if (project == "(root)" and (root_path / ".git").exists()) else 0
    p = root_path / project
    if not p.exists() or not p.is_dir():
        return 0
    if (p / ".git").exists():
        return 1
    try:
        for child in p.iterdir():
            if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                return 1
    except OSError:
        pass
    return 0


def expand_identifier_tokens(text: str | None) -> str:
    """Expand camelCase, PascalCase, acronym boundaries, and snake_case for FTS5 recall."""
    if not text:
        return ""
    out: list[str] = []
    seen_lower: set[str] = set()

    for raw_tok in re.findall(r"[A-Za-z0-9_]+", str(text)):
        tok = raw_tok.strip("_")
        if not tok:
            continue
        raw_low = raw_tok.lower()
        if raw_low not in seen_lower:
            seen_lower.add(raw_low)
            out.append(raw_tok)

        parts: list[str] = []
        for chunk in tok.split("_"):
            if not chunk:
                continue
            s1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", chunk)
            s2 = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s1)
            for p in s2.split():
                if p:
                    parts.append(p.lower())

        if len(parts) > 1 or (len(parts) == 1 and parts[0] != raw_low):
            for p in parts:
                if p not in seen_lower:
                    seen_lower.add(p)
                    out.append(p)

    return " ".join(out)


def _walk_project_files(
    project_dir: Path,
    extra_excludes: tuple[str, ...] = (),
) -> tuple[int, Counter[str], list[float]]:
    """Recursively walk project_dir skipping build/vendor/VCS/cache directories."""
    file_count = 0
    ext_counts: Counter[str] = Counter()
    mtimes: list[float] = []
    if not project_dir.exists() or not project_dir.is_dir():
        return 0, ext_counts, mtimes

    skip_names = set(SKIP_WALK_DIRS)
    skip_prefixes: list[str] = []
    for item in extra_excludes:
        norm = item.strip().strip("/")
        if not norm:
            continue
        if "/" in norm:
            skip_prefixes.append(norm)
        else:
            skip_names.add(norm)

    for dirpath, dirnames, filenames in os.walk(project_dir):
        rel_dir = Path(dirpath).relative_to(project_dir).as_posix()
        kept_dirs: list[str] = []
        for d in dirnames:
            if d.startswith(".") or d in skip_names:
                continue
            rel_child = d if rel_dir == "." else f"{rel_dir}/{d}"
            if any(
                rel_child == pref or rel_child.startswith(pref + "/")
                for pref in skip_prefixes
            ):
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in filenames:
            if fn.startswith("."):
                continue
            fp = Path(dirpath) / fn
            file_count += 1
            ext = fp.suffix.lower()
            if ext:
                ext_counts[ext] += 1
            try:
                mtimes.append(fp.stat().st_mtime)
            except OSError:
                pass

    return file_count, ext_counts, mtimes


def compute_languages_and_files(
    root_path: Path,
    project: str,
    manifest_paths: list[tuple[str, float | None]],
    extra_excludes: tuple[str, ...] = (),
) -> tuple[int, str | None, str | None]:
    """Return (file_count, last_modified_iso, primary_languages) for a project."""
    if project == "(external)":
        return 0, None, None

    ext_counts: Counter[str] = Counter()
    mtimes: list[float] = []

    if project == "(root)":
        seen_root_files: set[str] = set()
        for rel_path, mtime in manifest_paths:
            seen_root_files.add(rel_path)
            ext = Path(rel_path).suffix.lower()
            if ext:
                ext_counts[ext] += 1
            if mtime is not None:
                mtimes.append(mtime)
        if root_path.exists() and root_path.is_dir():
            for entry in sorted(root_path.iterdir(), key=lambda e: e.name):
                if entry.is_file() and not entry.name.startswith("."):
                    try:
                        mtimes.append(entry.stat().st_mtime)
                    except OSError:
                        pass
                    if entry.name not in seen_root_files:
                        seen_root_files.add(entry.name)
                        ext = entry.suffix.lower()
                        if ext:
                            ext_counts[ext] += 1
        file_count = len(seen_root_files)
    else:
        p = root_path / project
        disk_count, disk_exts, disk_mtimes = _walk_project_files(p, extra_excludes=extra_excludes)

        if manifest_paths:
            for rel_path, mtime in manifest_paths:
                ext = Path(rel_path).suffix.lower()
                if ext:
                    ext_counts[ext] += 1
                if mtime is not None:
                    mtimes.append(mtime)
            file_count = len(manifest_paths)
            mtimes.extend(disk_mtimes)
        else:
            file_count = disk_count
            ext_counts.update(disk_exts)
            mtimes.extend(disk_mtimes)

        if not mtimes and p.exists():
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                pass

    last_modified = iso_from_mtime(max(mtimes)) if mtimes else None

    primary_lang_counts: Counter[str] = Counter()
    secondary_lang_counts: Counter[str] = Counter()
    for ext, cnt in ext_counts.items():
        lang = EXT_TO_LANGUAGE.get(ext)
        if not lang:
            continue
        if ext in CODE_EXTENSIONS or ext in DOC_EXTENSIONS:
            primary_lang_counts[lang] += cnt
        else:
            secondary_lang_counts[lang] += cnt

    ordered_langs: list[str] = []
    for bucket in (primary_lang_counts, secondary_lang_counts):
        for lang, _ in sorted(bucket.items(), key=lambda kv: (-kv[1], kv[0])):
            if lang not in ordered_langs:
                ordered_langs.append(lang)
            if len(ordered_langs) >= 4:
                break
        if len(ordered_langs) >= 4:
            break

    primary_languages = ", ".join(ordered_langs) if ordered_langs else None
    return file_count, last_modified, primary_languages


def derive_project_summary_and_status(
    project: str,
    project_nodes: list[dict[str, Any]],
    superseded_node_ids: set[str],
    file_count: int,
    config: BrainGraphConfig | None = None,
) -> tuple[str, str]:
    """Derive grounded (summary, status) from project hub nodes, workspace state, and config."""
    if project == "(external)":
        return (
            "External library, standard-library, and unresolved AST import symbols referenced across workspace codebases.",
            "virtual",
        )

    if project == "(root)":
        root_docs = sorted({n["source_file"] for n in project_nodes if n.get("source_file")})
        doc_list = ", ".join(root_docs) if root_docs else "root-level workspace documents"
        return (
            f"Standalone root-level workspace files ({len(root_docs)} files): {doc_list}.",
            "active",
        )

    hub_nodes = sorted(
        [
            n
            for n in project_nodes
            if (
                "project_hub" in n["id"]
                or n["id"].endswith("_empty_placeholder")
                or n["label"].startswith("Project:")
                or n["label"].startswith("Placeholder:")
            )
            and not n["label"].startswith("Subproject:")
        ],
        key=lambda n: (-n["degree"], n["id"]),
    )
    hub_id_set = {n["id"] for n in hub_nodes}
    sub_hub_nodes = sorted(
        [
            n
            for n in project_nodes
            if n["label"].startswith("Subproject:")
            or ("project_hub" in n["id"] and n["id"] not in hub_id_set)
        ],
        key=lambda n: (-n["degree"], n["id"]),
    )

    primary_hub = hub_nodes[0] if hub_nodes else None
    summary_parts: list[str] = []
    if primary_hub:
        if primary_hub.get("rationale"):
            summary_parts.append(primary_hub["rationale"].strip())
        else:
            summary_parts.append(primary_hub["label"].strip())
    elif project_nodes:
        sem_docs = sorted(
            [n for n in project_nodes if n.get("origin") == "semantic"],
            key=lambda n: (-n["degree"], n["id"]),
        )
        if sem_docs:
            summary_parts.append(sem_docs[0]["label"])
        else:
            summary_parts.append(f"Workspace project directory '{project}' ({len(project_nodes)} graph nodes).")
    else:
        summary_parts.append(f"Top-level directory '{project}' ({file_count} files).")

    for sh in sub_hub_nodes:
        sub_label = re.sub(r"^Subproject:\s*", "", sh["label"]).strip()
        sub_rat = (sh.get("rationale") or "").strip()
        if sub_rat:
            summary_parts.append(f"Includes subproject {sub_label}: {sub_rat}")
        else:
            summary_parts.append(f"Includes subproject {sub_label}.")

    summary = " ".join(summary_parts)

    configured_status = config.project_status.get(project) if config else None
    if configured_status:
        return summary, configured_status

    summary_lower = summary.lower()
    if primary_hub and primary_hub["id"].endswith("_empty_placeholder"):
        status = "placeholder_superseded" if "superseded" in summary_lower else "placeholder"
    elif file_count == 0 and len(project_nodes) <= 1:
        status = "placeholder"
    elif "superseded by" in summary_lower:
        status = "superseded"
    elif any(n["id"] in superseded_node_ids for n in project_nodes):
        status = "superseded" if "superseded" in summary_lower else "active"
    else:
        status = "active"

    return summary, status


def clean_subject(label: str, max_len: int = 90) -> str:
    """Extract a clean, readable short subject title from a node label."""
    subj = re.sub(
        r"^(Project|Subproject|Placeholder|Synthesis|Contradiction|Discrepancy):\s*",
        "",
        label,
    ).strip()
    if " (" in subj:
        prefix = subj.split(" (", 1)[0].strip(" -—:")
        if len(prefix) >= 10:
            subj = prefix
    if len(subj) > max_len and ": " in subj:
        lead = subj.split(": ", 1)[0].strip()
        if 4 <= len(lead) <= max_len:
            subj = lead
    if len(subj) > max_len:
        subj = subj[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    return subj or label[:max_len]


def format_node_fact(node: dict[str, Any]) -> str:
    label = node["label"].strip()
    rationale = (node.get("rationale") or "").strip()
    if rationale and rationale.lower() not in label.lower():
        if label.endswith("."):
            return f"{label} {rationale}"
        return f"{label} — {rationale}"
    return label


def _unwrap_single_parens(text: str) -> str:
    """Unwrap outer (...) only if the opening '(' matches the final ')'."""
    s = text.strip()
    if len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        depth = 0
        for idx, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    return s
        return s[1:-1].strip()
    return s


def strip_subject_echo(
    subject: str,
    fact: str,
    category: str,
    project: str,
) -> tuple[str, str]:
    """Ensure fact never starts with subject verbatim, avoiding subject-echo bloat."""
    subj = re.sub(r"\s+", " ", subject).strip()
    body = re.sub(r"\s+", " ", fact).strip()

    body_unprefixed = re.sub(
        r"^(Project|Subproject|Placeholder|Synthesis|Contradiction|Discrepancy):\s*",
        "",
        body,
    ).strip()

    cat_titles = {
        "identity": "Profile & Credential",
        "career": "Role Summary",
        "family_brand": "Family & Brand Detail",
        "project": "Project Summary",
        "strength": "Engineering Strength",
        "architecture": "Architecture Invariant",
        "risk_or_contradiction": "Open Risk",
    }

    def _contextual_subject() -> str:
        base_title = cat_titles.get(category, "Detail")
        proj_tag = project if project and project not in ("(root)", "(external)") else "Workspace"
        return f"{base_title} ({proj_tag})"

    if subj.endswith("…"):
        if " — " in body_unprefixed:
            left_part, right_part = body_unprefixed.split(" — ", 1)
            stem = subj[:-1].rstrip().lower()
            if left_part.lower().startswith(stem) and len(right_part.strip()) >= 12:
                subj = left_part[:72].rsplit(" ", 1)[0].rstrip(" ,;:-") if len(left_part) > 75 else left_part
                body = right_part.strip()
                if not body.lower().startswith(subj.lower()):
                    return subj, body
        if ": " in body_unprefixed:
            left, right = body_unprefixed.split(": ", 1)
            if 4 <= len(left.strip()) <= 65 and len(right.strip()) >= 10:
                subj = left.strip()
                body = right.strip()
                if not body.lower().startswith(subj.lower()):
                    return subj, body
        subj = _contextual_subject()
        body = body_unprefixed
        return subj, body

    def _strip_leading_match(s: str, text: str) -> str | None:
        if not s:
            return None
        if text.lower().startswith(s.lower()):
            return text[len(s):]
        return None

    rem = _strip_leading_match(subj, body_unprefixed)
    if rem is not None:
        cleaned_rem = rem.lstrip(" \t—–-:;,.")
        m_paren_lead = re.match(r"^\(([^()]+)\)\s*(?:[—–\-:]\s*)?(.*)$", cleaned_rem)
        if m_paren_lead and m_paren_lead.group(2).strip():
            lead = m_paren_lead.group(1).strip()
            tail = m_paren_lead.group(2).strip()
            if tail[0] in (",", ";"):
                cleaned_rem = f"({lead}){tail}"
            elif tail[0] in ("&", "+", "/"):
                cleaned_rem = f"({lead}) {tail}"
            elif tail.startswith(("Organization:", "Key deliverables:", "[")):
                cleaned_rem = f"{lead}. {tail}"
            else:
                cleaned_rem = f"{lead} — {tail}"
        else:
            cleaned_rem = _unwrap_single_parens(cleaned_rem)

        if len(cleaned_rem) >= 8:
            body = cleaned_rem
        else:
            split_done = False
            for sep in (": ", " — ", " - "):
                if sep in body_unprefixed:
                    left, right = body_unprefixed.split(sep, 1)
                    if len(left.strip()) >= 4 and len(right.strip()) >= 8:
                        subj = left.strip()
                        body = right.strip()
                        split_done = True
                        break
            if not split_done:
                subj = _contextual_subject()
                body = body_unprefixed
    else:
        if body_unprefixed != body and _strip_leading_match(subj, body_unprefixed) is None:
            body = body_unprefixed

    if body.lower().startswith(subj.lower()):
        subj = _contextual_subject()

    return subj, body


def _matches_any_pattern(text: str, patterns: tuple[str, ...]) -> bool:
    if not text or not patterns:
        return False
    low = text.lower()
    for pat in patterns:
        p = pat.lower()
        if any(ch in p for ch in "*?[]"):
            if fnmatch.fnmatch(low, p):
                return True
        elif p in low:
            return True
    return False


def _infer_risk_target_project(
    anchor: dict[str, Any],
    other: dict[str, Any] | None,
    fact_text: str,
    known_projects: set[str],
    project_aliases: dict[str, str],
) -> str:
    """Tag risk_or_contradiction rows with their target workspace project when inferable."""
    proj = anchor["project"]
    if other and other["project"] not in ("(root)", "(external)", proj):
        return other["project"]

    blob = f"{anchor['id']} {anchor.get('source_file') or ''} {anchor['label']} {fact_text}".lower()
    for alias, canonical in project_aliases.items():
        if alias.lower() in blob:
            return canonical
    for kp in sorted(known_projects, key=len, reverse=True):
        if kp in ("(root)", "(external)"):
            continue
        if kp.lower() in blob or kp.lower().replace("-", "_") in blob:
            return kp
    return proj


def _resolve_owner_node_ids(
    nodes_by_id: dict[str, dict[str, Any]],
    config: BrainGraphConfig,
) -> set[str]:
    """Return owner node IDs from config.owner.node_ids or name/alias match."""
    owner_ids: set[str] = {nid for nid in config.owner.node_ids if nid in nodes_by_id}
    if owner_ids or not config.owner.is_configured:
        return owner_ids

    names = {config.owner.name.strip().lower()} if config.owner.name.strip() else set()
    names.update(a.strip().lower() for a in config.owner.aliases if a.strip())
    for nid, n in nodes_by_id.items():
        if n["origin"] != "semantic":
            continue
        lbl = n["label"].strip().lower()
        if lbl in names:
            owner_ids.add(nid)
    return owner_ids


def extract_profile_facts(
    nodes_by_id: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    top_dirs: set[str],
    config: BrainGraphConfig | None = None,
) -> list[dict[str, Any]]:
    """Extract grounded, deduplicated, target-tagged profile_facts from graph.json."""
    cfg = config or resolve_config()
    out_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in edges:
        out_edges[e["source_id"]].append(e)

    facts: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    seen_about_node_ids: set[str] = set()
    seen_fact_norm: set[tuple[str, str]] = set()

    ABOUT_CATEGORIES = frozenset({"identity", "career", "family_brand", "project"})

    def add_fact(
        category: str,
        subject: str,
        fact: str,
        node: dict[str, Any],
        confidence: str = "EXTRACTED",
        project_override: str | None = None,
        dedupe_key: str | None = None,
    ) -> None:
        raw_fact = re.sub(r"\s+", " ", fact).strip()
        if not raw_fact:
            return
        target_project = project_override or node["project"]
        subj_clean, fact_clean = strip_subject_echo(subject, raw_fact, category, target_project)
        if not fact_clean:
            return

        if category in ABOUT_CATEGORIES and node["id"] in seen_about_node_ids:
            return

        dkey = (category, dedupe_key or node["id"])
        norm = (category, re.sub(r"[^a-z0-9]+", " ", fact_clean.lower()).strip()[:110])
        if dkey in seen_keys or norm in seen_fact_norm:
            return

        seen_keys.add(dkey)
        seen_fact_norm.add(norm)
        if category in ABOUT_CATEGORIES:
            seen_about_node_ids.add(node["id"])

        facts.append(
            {
                "category": category,
                "subject": subj_clean,
                "fact": fact_clean,
                "project": target_project,
                "source_file": node.get("source_file"),
                "node_id": node["id"],
                "confidence": confidence,
            }
        )

    owner_node_ids = _resolve_owner_node_ids(nodes_by_id, cfg)

    # ------------------------------------------------------------------
    # 1 & 2 & 3. OWNER-SCOPED FACTS (only when owner is configured)
    # ------------------------------------------------------------------
    if cfg.owner.is_configured and owner_node_ids:
        for oid in sorted(owner_node_ids):
            owner_node = nodes_by_id[oid]
            add_fact(
                "identity",
                "Owner Profile",
                format_node_fact(owner_node),
                owner_node,
                "EXTRACTED",
            )

        identity_rels = set(cfg.fact_rules.identity_relations)
        for e in edges:
            if e["relation"] in identity_rels and e["source_id"] in owner_node_ids:
                tgt = nodes_by_id[e["target_id"]]
                if e["relation"] == "built":
                    add_fact(
                        "project",
                        clean_subject(tgt["label"]),
                        format_node_fact(tgt),
                        tgt,
                        e.get("confidence") or "EXTRACTED",
                    )
                else:
                    add_fact(
                        "identity",
                        clean_subject(tgt["label"]),
                        format_node_fact(tgt),
                        tgt,
                        e.get("confidence") or "EXTRACTED",
                    )

        career_rels = set(cfg.fact_rules.career_relations)
        exclude_career_pats = cfg.fact_rules.exclude_career_source_patterns
        role_edges = [
            e
            for e in edges
            if e["relation"] in career_rels and e["source_id"] in owner_node_ids
        ]
        role_edges.sort(key=lambda e: e["target_id"])
        for e in role_edges:
            role = nodes_by_id[e["target_id"]]
            sf = role.get("source_file") or ""
            if exclude_career_pats and _matches_any_pattern(f"{sf} {role['id']}", exclude_career_pats):
                continue

            orgs = [
                nodes_by_id[oe["target_id"]]["label"]
                for oe in out_edges[role["id"]]
                if oe["relation"] == "at_organization"
            ]
            deliverables = [
                nodes_by_id[oe["target_id"]]["label"]
                for oe in out_edges[role["id"]]
                if oe["relation"] in ("delivered", "authored", "conducted")
            ]
            parts = [format_node_fact(role)]
            if orgs:
                parts.append(f"Organization: {'; '.join(dict.fromkeys(orgs))}.")
            if deliverables:
                parts.append(f"Key deliverables: {'; '.join(dict.fromkeys(deliverables))}.")
            add_fact(
                "career",
                clean_subject(role["label"]),
                " ".join(parts),
                role,
                e.get("confidence") or "EXTRACTED",
            )

        family_set = set(cfg.fact_rules.family_projects)
        if family_set:
            for nid, n in sorted(nodes_by_id.items()):
                if n["origin"] != "semantic" or n["project"] not in family_set:
                    continue
                if (
                    "project_hub" in nid
                    or n["label"].startswith("Project:")
                    or n.get("rationale")
                ):
                    add_fact("family_brand", clean_subject(n["label"]), format_node_fact(n), n, "EXTRACTED")

    # ------------------------------------------------------------------
    # 4. PROJECTS: project hubs, subprojects, placeholders
    # ------------------------------------------------------------------
    for nid, n in sorted(nodes_by_id.items()):
        if n["origin"] != "semantic":
            continue
        if (
            "project_hub" in nid
            or nid.endswith("_empty_placeholder")
            or n["label"].startswith("Project:")
            or n["label"].startswith("Subproject:")
            or n["label"].startswith("Placeholder:")
        ):
            add_fact("project", clean_subject(n["label"]), format_node_fact(n), n, "EXTRACTED")

    # ------------------------------------------------------------------
    # 5. STRENGTH & ARCHITECTURE: generic semantic rationale extraction
    # ------------------------------------------------------------------
    arch_re = re.compile(
        r"(architectur|invariant|rls|row[-_ ]level|outbox|pipeline|schema|protocol|"
        r"security|sandbox|normaliz|rationale|design|pattern|fallback|degradation)",
        re.I,
    )
    strength_re = re.compile(
        r"(working[-_ ]habit|hardening|audit|benchmark|spec[-_ ]first|guardrail|verification|cadence)",
        re.I,
    )
    for nid, n in sorted(nodes_by_id.items()):
        if n["origin"] != "semantic" or nid in seen_about_node_ids:
            continue
        blob = f"{nid} {n['label']}"
        if strength_re.search(blob) and (n.get("rationale") or n["degree"] >= 2):
            add_fact("strength", clean_subject(n["label"]), format_node_fact(n), n, "EXTRACTED")
        elif arch_re.search(blob) and (n.get("rationale") or n["degree"] >= 2):
            add_fact("architecture", clean_subject(n["label"]), format_node_fact(n), n, "EXTRACTED")

    # ------------------------------------------------------------------
    # 6. RISK_OR_CONTRADICTION: contradicts / warns_about edges + semantic scan
    # ------------------------------------------------------------------
    exclude_risk_pats = cfg.fact_rules.exclude_risk_patterns
    seen_risk_anchor_ids: set[str] = set()
    known_projects = set(top_dirs) | {n["project"] for n in nodes_by_id.values()}

    for e in edges:
        rel = e["relation"]
        if rel in ("contradicts", "warns_about", "warns_not_to_touch_sibling"):
            src = nodes_by_id[e["source_id"]]
            tgt = nodes_by_id[e["target_id"]]
            if rel == "contradicts":
                anchor, other = src, tgt
                subj = f"Contradiction: {clean_subject(tgt['label'], 65)}"
                fact_text = f"{format_node_fact(src)} [contradicts {tgt['label']}]"
            elif rel == "warns_not_to_touch_sibling":
                anchor, other = src, tgt
                subj = f"Isolation Warning: {clean_subject(tgt['label'], 65)}"
                fact_text = f"{format_node_fact(src)} [warns not to modify sibling project {tgt['label']}]"
            else:
                anchor = tgt if any(w in tgt["id"] for w in ("warning", "rls", "advisor", "trap")) else src
                other = src if anchor is tgt else tgt
                subj = f"Warning: {clean_subject(anchor['label'], 70)}"
                fact_text = f"{format_node_fact(anchor)} (context: {other['label']})"

            if exclude_risk_pats and _matches_any_pattern(
                f"{anchor['id']} {anchor.get('source_file') or ''} {fact_text}",
                exclude_risk_pats,
            ):
                continue

            target_proj = _infer_risk_target_project(
                anchor, other, fact_text, known_projects, cfg.project_aliases
            )
            add_fact(
                "risk_or_contradiction",
                subj,
                fact_text,
                anchor,
                e.get("confidence") or "EXTRACTED",
                project_override=target_proj,
                dedupe_key=f"{anchor['id']}::{rel}::{other['id']}",
            )
            seen_risk_anchor_ids.add(anchor["id"])

    risk_node_re = re.compile(
        r"(contradict|discrepanc|doc_drift|rls_off|rls_disabled|"
        r"security_leads|secrets_in_chat|plaintext_keys|unproven_runtime_risk|"
        r"risk_matrix|business_model_tbd)",
        re.I,
    )
    explicit_label_re = re.compile(
        r"^(contradiction:|discrepancy:|unproven-at-runtime|critical\b|warning:)",
        re.I,
    )
    for nid, n in sorted(nodes_by_id.items()):
        if n["origin"] != "semantic" or nid in seen_risk_anchor_ids:
            continue
        if exclude_risk_pats and _matches_any_pattern(
            f"{nid} {n.get('source_file') or ''} {n['label']}",
            exclude_risk_pats,
        ):
            continue
        if risk_node_re.search(nid) or explicit_label_re.search(n["label"]):
            ft = format_node_fact(n)
            target_proj = _infer_risk_target_project(
                n, None, ft, known_projects, cfg.project_aliases
            )
            add_fact(
                "risk_or_contradiction",
                clean_subject(n["label"]),
                ft,
                n,
                "EXTRACTED",
                project_override=target_proj,
            )
            seen_risk_anchor_ids.add(nid)

    return facts


def build_db(
    config: BrainGraphConfig | None = None,
    *,
    graph_path: Path | None = None,
    labels_path: Path | None = None,
    manifest_path: Path | None = None,
    out_path: Path | None = None,
    root_path: Path | None = None,
) -> dict[str, Any]:
    """Build SQLite + FTS5 knowledge graph DB from Graphify outputs."""
    cfg = config or resolve_config(
        workspace=root_path,
        db_path=out_path,
        graph_path=graph_path,
    )

    g_path = Path(graph_path) if graph_path is not None else cfg.graph_path
    l_path = Path(labels_path) if labels_path is not None else cfg.labels_path
    m_path = Path(manifest_path) if manifest_path is not None else cfg.manifest_path
    o_path = Path(out_path) if out_path is not None else cfg.db_path
    r_path = Path(root_path).resolve() if root_path is not None else cfg.workspace

    if not g_path.exists():
        raise FileNotFoundError(f"graph.json not found: {g_path}")

    graph_bytes = g_path.read_bytes()
    graph_sha256 = hashlib.sha256(graph_bytes).hexdigest()
    graph_data = json.loads(graph_bytes.decode("utf-8"))

    labels_raw: dict[str, str] = {}
    if l_path.exists():
        labels_raw = json.loads(l_path.read_text(encoding="utf-8"))
    labels_map: dict[int, str] = {int(k): str(v) for k, v in labels_raw.items()}

    manifest_raw: dict[str, Any] = {}
    if m_path.exists():
        manifest_raw = json.loads(m_path.read_text(encoding="utf-8"))

    top_dirs, root_files = discover_workspace_entries(r_path)

    raw_nodes = graph_data.get("nodes", [])
    raw_edges = graph_data.get("links")
    if raw_edges is None:
        raw_edges = graph_data.get("edges", [])
    raw_hyperedges = graph_data.get("hyperedges", [])

    # Pass 1: Normalize nodes & derive projects
    nodes_by_id: dict[str, dict[str, Any]] = {}
    community_labels: dict[int, str] = dict(labels_map)

    for rn in raw_nodes:
        nid = str(rn["id"])
        sf = normalize_source_file(rn.get("source_file"), r_path)
        project = derive_project(sf, top_dirs, root_files)
        raw_origin = rn.get("_origin")
        origin = str(raw_origin) if raw_origin else "semantic"

        comm_raw = rn.get("community")
        comm_id = int(comm_raw) if comm_raw is not None else None
        if comm_id is not None and comm_id not in community_labels:
            community_labels[comm_id] = str(rn.get("community_name") or f"Community {comm_id}")

        extra = {k: v for k, v in rn.items() if k not in KNOWN_NODE_KEYS and v is not None}
        extra_json = json.dumps(extra, ensure_ascii=False, sort_keys=True) if extra else None

        nodes_by_id[nid] = {
            "id": nid,
            "label": str(rn.get("label") or nid),
            "project": project,
            "file_type": rn.get("file_type"),
            "origin": origin,
            "source_file": sf,
            "source_location": (str(rn["source_location"]) if rn.get("source_location") else None),
            "community_id": comm_id,
            "degree": 0,
            "cross_project_degree": 0,
            "rationale": (str(rn["rationale"]).strip() if rn.get("rationale") else None),
            "author": rn.get("author"),
            "contributor": rn.get("contributor"),
            "source_url": rn.get("source_url"),
            "captured_at": rn.get("captured_at"),
            "extra_json": extra_json,
        }

    # Pass 2: Normalize edges, compute degrees & attach rationale_for text
    valid_edges: list[dict[str, Any]] = []
    skipped_edges = 0
    rationale_for_map: dict[str, list[str]] = defaultdict(list)
    superseded_node_ids: set[str] = set()

    for re_edge in raw_edges:
        src = str(re_edge.get("source", ""))
        tgt = str(re_edge.get("target", ""))
        if src not in nodes_by_id or tgt not in nodes_by_id:
            skipped_edges += 1
            print(
                f"[warn] skipping edge with missing endpoint: {src!r} -> {tgt!r}",
                file=sys.stderr,
            )
            continue

        sp = nodes_by_id[src]["project"]
        tp = nodes_by_id[tgt]["project"]
        is_real_cross = 1 if (sp != tp and sp != "(external)" and tp != "(external)") else 0

        nodes_by_id[src]["degree"] += 1
        nodes_by_id[tgt]["degree"] += 1
        if is_real_cross:
            nodes_by_id[src]["cross_project_degree"] += 1
            nodes_by_id[tgt]["cross_project_degree"] += 1

        rel = re_edge.get("relation")
        if rel == "rationale_for":
            src_label = nodes_by_id[src]["label"].strip()
            if src_label and src_label not in rationale_for_map[tgt]:
                rationale_for_map[tgt].append(src_label)
        elif rel == "supersedes":
            superseded_node_ids.add(tgt)

        sf_edge = normalize_source_file(re_edge.get("source_file"), r_path)
        valid_edges.append(
            {
                "source_id": src,
                "target_id": tgt,
                "relation": rel,
                "confidence": re_edge.get("confidence"),
                "confidence_score": (
                    float(re_edge["confidence_score"])
                    if re_edge.get("confidence_score") is not None
                    else None
                ),
                "weight": (
                    float(re_edge["weight"])
                    if re_edge.get("weight") is not None
                    else None
                ),
                "source_file": sf_edge,
                "source_location": (
                    str(re_edge["source_location"])
                    if re_edge.get("source_location")
                    else None
                ),
                "is_cross_project": is_real_cross,
                "source_project": sp,
                "target_project": tp,
            }
        )

    for nid, rat_texts in rationale_for_map.items():
        existing = (nodes_by_id[nid]["rationale"] or "").strip()
        additions = [t for t in rat_texts if t and t.lower() not in existing.lower()]
        if additions:
            if existing:
                nodes_by_id[nid]["rationale"] = f"{existing} | {' | '.join(additions)}"
            else:
                nodes_by_id[nid]["rationale"] = " | ".join(additions)

    # Pass 3: Normalize hyperedges
    valid_hyperedges: list[dict[str, Any]] = []
    valid_he_members: list[tuple[str, str]] = []
    skipped_he_members = 0
    seen_he_ids: Counter[str] = Counter()

    for he in raw_hyperedges:
        base_hid = str(he["id"])
        seen_he_ids[base_hid] += 1
        if seen_he_ids[base_hid] == 1:
            hid = base_hid
        else:
            hid = f"{base_hid}__{seen_he_ids[base_hid]}"
            print(
                f"[warn] disambiguating duplicate hyperedge id {base_hid!r} -> {hid!r}",
                file=sys.stderr,
            )

        seen_m: set[str] = set()
        members: list[str] = []
        for mid in he.get("nodes", []):
            mid_s = str(mid)
            if mid_s not in nodes_by_id:
                skipped_he_members += 1
                print(
                    f"[warn] skipping missing hyperedge member {mid_s!r} in {hid!r}",
                    file=sys.stderr,
                )
                continue
            if mid_s not in seen_m:
                seen_m.add(mid_s)
                members.append(mid_s)
                valid_he_members.append((hid, mid_s))

        valid_hyperedges.append(
            {
                "id": hid,
                "label": str(he.get("label") or hid),
                "relation": he.get("relation"),
                "confidence": he.get("confidence"),
                "confidence_score": (
                    float(he["confidence_score"])
                    if he.get("confidence_score") is not None
                    else None
                ),
                "source_file": normalize_source_file(he.get("source_file"), r_path),
                "node_count": len(members),
            }
        )

    # Pass 4: Build communities table rows
    comm_nodes: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for n in nodes_by_id.values():
        if n["community_id"] is not None:
            comm_nodes[n["community_id"]].append(n)

    community_rows: list[tuple[int, str, int, str | None, str]] = []
    for cid in sorted(community_labels.keys()):
        cnodes = comm_nodes.get(cid, [])
        non_ext_proj = Counter(n["project"] for n in cnodes if n["project"] != "(external)")
        if non_ext_proj:
            primary_project = sorted(non_ext_proj.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        elif cnodes:
            all_proj = Counter(n["project"] for n in cnodes)
            primary_project = sorted(
                all_proj.items(),
                key=lambda kv: (kv[0] == "(external)", -kv[1], kv[0]),
            )[0][0]
        else:
            primary_project = None

        top5 = sorted(cnodes, key=lambda n: (-n["degree"], -n["cross_project_degree"], n["id"]))[:5]
        top_nodes_json = json.dumps(
            [
                {
                    "id": n["id"],
                    "label": n["label"],
                    "project": n["project"],
                    "degree": n["degree"],
                }
                for n in top5
            ],
            ensure_ascii=False,
        )
        community_rows.append((cid, community_labels[cid], len(cnodes), primary_project, top_nodes_json))

    # Pass 5: Build projects table rows
    all_projects = sorted(top_dirs | {n["project"] for n in nodes_by_id.values()} | {"(root)", "(external)"})
    nodes_by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n in nodes_by_id.values():
        nodes_by_project[n["project"]].append(n)

    edge_count_by_project: Counter[str] = Counter()
    cross_edge_by_project: Counter[str] = Counter()
    for e in valid_edges:
        sp = e["source_project"]
        tp = e["target_project"]
        edge_count_by_project[sp] += 1
        if tp != sp:
            edge_count_by_project[tp] += 1
            if e["is_cross_project"]:
                cross_edge_by_project[sp] += 1
                cross_edge_by_project[tp] += 1

    manifest_by_project: dict[str, list[tuple[str, float | None]]] = defaultdict(list)
    for m_path_str, m_info in manifest_raw.items():
        norm_p = normalize_source_file(m_path_str, r_path)
        if not norm_p:
            continue
        proj = derive_project(norm_p, top_dirs, root_files)
        mtime = m_info.get("mtime") if isinstance(m_info, dict) else None
        manifest_by_project[proj].append((norm_p, mtime))

    project_rows: list[tuple[Any, ...]] = []
    for proj in all_projects:
        pnodes = nodes_by_project.get(proj, [])
        ast_cnt = sum(1 for n in pnodes if n["origin"] == "ast")
        sem_cnt = len(pnodes) - ast_cnt
        file_count, last_modified, primary_languages = compute_languages_and_files(
            r_path,
            proj,
            manifest_by_project.get(proj, []),
            extra_excludes=cfg.exclude_paths,
        )
        summary, status = derive_project_summary_and_status(
            proj, pnodes, superseded_node_ids, file_count, config=cfg
        )
        if proj == "(root)":
            category = "workspace_root"
        elif proj == "(external)":
            category = "external_symbols"
        else:
            category = cfg.project_categories.get(proj, "project")
        has_git = detect_has_git(r_path, proj)

        project_rows.append(
            (
                proj,
                category,
                summary,
                status,
                len(pnodes),
                ast_cnt,
                sem_cnt,
                edge_count_by_project[proj],
                cross_edge_by_project[proj],
                file_count,
                last_modified,
                has_git,
                primary_languages,
            )
        )

    # Pass 6: Extract grounded profile_facts
    facts = extract_profile_facts(nodes_by_id, valid_edges, top_dirs, config=cfg)

    # Pass 7: Atomic write via unique NamedTemporaryFile, verify integrity, chmod 0o600, os.replace
    o_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=o_path.parent,
        prefix=".brain_graph_",
        suffix=".tmp",
        delete=False,
    ) as tf:
        tmp_path = Path(tf.name)

    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    config_hash = cfg.config_hash()

    try:
        conn = sqlite3.connect(str(tmp_path))
        try:
            conn.executescript(SCHEMA_SQL)

            with conn:
                conn.executemany(
                    """
                    INSERT INTO projects (
                        project, category, summary, status, node_count, ast_nodes,
                        semantic_nodes, edge_count, cross_project_edges, file_count,
                        last_modified, has_git, primary_languages
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    project_rows,
                )

                conn.executemany(
                    """
                    INSERT INTO communities (
                        community_id, label, node_count, primary_project, top_nodes_json
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    community_rows,
                )

                conn.executemany(
                    """
                    INSERT INTO nodes (
                        id, label, project, file_type, origin, source_file,
                        source_location, community_id, degree, cross_project_degree,
                        rationale, author, contributor, source_url, captured_at, extra_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            n["id"],
                            n["label"],
                            n["project"],
                            n["file_type"],
                            n["origin"],
                            n["source_file"],
                            n["source_location"],
                            n["community_id"],
                            n["degree"],
                            n["cross_project_degree"],
                            n["rationale"],
                            n["author"],
                            n["contributor"],
                            n["source_url"],
                            n["captured_at"],
                            n["extra_json"],
                        )
                        for n in nodes_by_id.values()
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO edges (
                        source_id, target_id, relation, confidence, confidence_score,
                        weight, source_file, source_location, is_cross_project,
                        source_project, target_project
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e["source_id"],
                            e["target_id"],
                            e["relation"],
                            e["confidence"],
                            e["confidence_score"],
                            e["weight"],
                            e["source_file"],
                            e["source_location"],
                            e["is_cross_project"],
                            e["source_project"],
                            e["target_project"],
                        )
                        for e in valid_edges
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO hyperedges (
                        id, label, relation, confidence, confidence_score,
                        source_file, node_count
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            h["id"],
                            h["label"],
                            h["relation"],
                            h["confidence"],
                            h["confidence_score"],
                            h["source_file"],
                            h["node_count"],
                        )
                        for h in valid_hyperedges
                    ],
                )

                conn.executemany(
                    "INSERT INTO hyperedge_members (hyperedge_id, node_id) VALUES (?, ?)",
                    valid_he_members,
                )

                conn.executemany(
                    """
                    INSERT INTO profile_facts (
                        category, subject, fact, project, source_file, node_id, confidence
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            f["category"],
                            f["subject"],
                            f["fact"],
                            f["project"],
                            f["source_file"],
                            f["node_id"],
                            f["confidence"],
                        )
                        for f in facts
                    ],
                )

                nodes_fts_rows = [
                    (
                        n["id"],
                        n["label"] or "",
                        expand_identifier_tokens(n["label"]),
                        n["project"] or "",
                        n["file_type"] or "",
                        n["source_file"] or "",
                        n["rationale"] or "",
                        community_labels.get(n["community_id"], "")
                        if n["community_id"] is not None
                        else "",
                    )
                    for n in nodes_by_id.values()
                ]
                conn.executemany(
                    """
                    INSERT INTO nodes_fts (
                        id, label, label_tokens, project, file_type, source_file, rationale, community_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    nodes_fts_rows,
                )

                fact_id_rows = conn.execute(
                    "SELECT id, category, subject, fact, project FROM profile_facts ORDER BY id ASC"
                ).fetchall()
                facts_fts_rows = [
                    (
                        str(fid),
                        cat or "",
                        subj or "",
                        fact_txt or "",
                        expand_identifier_tokens(f"{subj or ''} {fact_txt or ''}"),
                        proj or "",
                    )
                    for fid, cat, subj, fact_txt, proj in fact_id_rows
                ]
                conn.executemany(
                    """
                    INSERT INTO facts_fts (
                        fact_id, category, subject, fact, fact_tokens, project
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    facts_fts_rows,
                )

                meta_rows = [
                    ("schema_version", SCHEMA_VERSION),
                    ("built_at", built_at),
                    ("root_path", str(r_path)),
                    ("graph_sha256", graph_sha256),
                    ("config_hash", config_hash),
                    ("node_count", str(len(nodes_by_id))),
                    ("edge_count", str(len(valid_edges))),
                    ("hyperedge_count", str(len(valid_hyperedges))),
                    ("community_count", str(len(community_rows))),
                    ("project_count", str(len(project_rows))),
                    ("fact_count", str(len(facts))),
                    ("manifest_file_count", str(len(manifest_raw))),
                ]
                conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_rows)

            conn.executescript(INDEXES_AND_VIEWS_SQL)
            conn.execute("ANALYZE")

            fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise RuntimeError(f"PRAGMA foreign_key_check failed: {fk_errors[:5]}")

            integrity = conn.execute("PRAGMA integrity_check").fetchall()
            if integrity != [("ok",)]:
                raise RuntimeError(f"PRAGMA integrity_check failed: {integrity}")

            conn.execute("PRAGMA journal_mode = DELETE")
        finally:
            conn.close()

        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, o_path)
    except BaseException:
        for stale in (tmp_path, Path(str(tmp_path) + "-wal"), Path(str(tmp_path) + "-shm")):
            try:
                stale.unlink()
            except FileNotFoundError:
                pass
        raise

    for sidecar in (Path(str(o_path) + "-wal"), Path(str(o_path) + "-shm")):
        if sidecar.exists():
            sidecar.unlink()

    return {
        "out_path": str(o_path),
        "size_bytes": o_path.stat().st_size,
        "graph_sha256": graph_sha256,
        "config_hash": config_hash,
        "built_at": built_at,
        "nodes": len(nodes_by_id),
        "edges": len(valid_edges),
        "skipped_edges": skipped_edges,
        "hyperedges": len(valid_hyperedges),
        "hyperedge_members": len(valid_he_members),
        "skipped_he_members": skipped_he_members,
        "communities": len(community_rows),
        "projects": len(project_rows),
        "profile_facts": len(facts),
        "fact_categories": dict(Counter(f["category"] for f in facts)),
    }
