"""Obsidian-synced persistent memory store for brain-graph-mcp.

Source of truth:
    memories.md  (human-editable Markdown / Obsidian note)
Shadow FTS5 index:
    brain_memories.db  (mode 0o600)

Zero third-party dependencies (Python 3 stdlib only). Automatically detects
external edits in Obsidian via (mtime_ns, size, ino) checks on every read,
search, or write, and incrementally re-syncs the SQLite FTS5 index with
camelCase/snake_case token expansion.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import BrainGraphConfig, ENV_MEMORIES_DB, ENV_MEMORIES_MD, resolve_config

VALID_CATEGORIES: tuple[str, ...] = (
    "preference",
    "fact",
    "decision",
    "goal",
    "project_note",
)

CATEGORY_HEADINGS: dict[str, str] = {
    "preference": "Preferences",
    "fact": "Facts",
    "decision": "Decisions",
    "goal": "Goals",
    "project_note": "Project Notes",
}

_HEADING_TO_CATEGORY: dict[str, str] = {
    "preference": "preference",
    "preferences": "preference",
    "fact": "fact",
    "facts": "fact",
    "decision": "decision",
    "decisions": "decision",
    "goal": "goal",
    "goals": "goal",
    "project note": "project_note",
    "project notes": "project_note",
    "project_note": "project_note",
    "project_notes": "project_note",
    "project": "project_note",
    "projects": "project_note",
    "notes": "project_note",
}

MAX_CONTENT_CHARS = 2000
MAX_SUBJECT_CHARS = 120
MAX_PROJECT_CHARS = 100
MAX_TAGS = 12
MAX_TAG_CHARS = 50
MAX_LIST_LIMIT = 200

SCHEMA_VERSION = "1"


class MemoryValidationError(ValueError):
    """Raised when memory input fails validation, secret checks, or ID lookup."""


# High-precision secret/credential patterns refused before writing to disk.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "OpenAI/Anthropic/Stripe API key",
        re.compile(
            r"(?:(?<![A-Za-z0-9_-])sk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{20,}"
            r"|(?<![A-Za-z0-9_-])sk_(?:live|test)_[A-Za-z0-9]{16,})"
        ),
    ),
    (
        "Google API key",
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"),
    ),
    (
        "GitHub token",
        re.compile(
            r"(?:(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}"
            r"|(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{20,})"
        ),
    ),
    (
        "AWS access key ID",
        re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"),
    ),
    (
        "Slack token",
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[0-9A-Za-z-]{10,}"),
    ),
    (
        "JWT token",
        re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    ),
    (
        "PEM private key",
        re.compile(r"-----BEGIN [^\n\r]*PRIVATE KEY-----", re.IGNORECASE),
    ),
    (
        "Database URL with embedded password",
        re.compile(
            r"(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis)://[^/\s:@]+:[^/\s@]+@",
            re.IGNORECASE,
        ),
    ),
)

_STRUCTURED_BULLET_RE = re.compile(
    r"^(?P<indent>[ \t]*)[-*]\s+"
    r"`\[(?P<id>mem_[A-Za-z0-9_-]+)\]`\s+"
    r"(?:\*\*(?P<subject>(?:(?!\*\*).)+?)\*\*\s*)?"
    r"(?:\*\((?P<meta>.+?)\)\*\s*)?"
    r"(?::\s*|\s*)"
    r"(?P<content>.+?)\s*$"
)

_PLAIN_BULLET_RE = re.compile(r"^(?P<indent>[ \t]{0,1})[-*]\s+(?P<body>.+)$")
_HR_RE = re.compile(r"^\s*[-*_](?:\s*[-*_]){2,}\s*$")
_PLAIN_BOLD_SUBJECT_RE = re.compile(
    r"^\*\*(?P<subject>(?:(?!\*\*).)+?)\*\*\s*(?:[:—–-]\s+)(?P<content>.+)$"
)
_INLINE_HASHTAG_RE = re.compile(r"(?<!\S)#([A-Za-z][A-Za-z0-9_-]{0,39})\b")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:T[0-9:.]+Z?)?$")
_HEADING_L2_RE = re.compile(r"^##\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format with microsecond precision."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _mtime_to_iso(mtime_ns: int) -> str:
    """Convert nanosecond file mtime to UTC ISO-8601 string."""
    dt = datetime.fromtimestamp(mtime_ns / 1_000_000_000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _norm_project(project: str | None) -> str:
    """Normalize project name for case/separator-insensitive matching."""
    if not project:
        return ""
    return re.sub(r"[\s_-]+", "", project.strip().lower())


def _collapse_ws(text: str) -> str:
    """Collapse embedded newlines and redundant whitespace into single spaces."""
    return re.sub(r"[\r\n\t]+", " ", text).strip()


def _escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcard characters with backslash."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def expand_identifier_tokens(text: str) -> str:
    """Expand camelCase, PascalCase, snake_case, and kebab-case tokens for FTS5."""
    if not text:
        return ""
    cleaned = re.sub(r"(?<=[^\W\d_])['’]s\b", "", text)
    raw_chunks = re.findall(r"[^\W]+", cleaned, flags=re.UNICODE)
    out: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip().lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t)

    for chunk in raw_chunks:
        parts = [p for p in chunk.split("_") if p]
        if not parts:
            continue
        _add(chunk)
        # Split underscores first, then camelCase / acronym boundaries
        for part in parts:
            _add(part)
            split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", part)
            split_camel = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", split_camel)
            for sub in split_camel.split():
                _add(sub)
    return " ".join(out)


def sanitize_fts_tokens(query: str) -> list[str]:
    """Extract safe, Unicode-aware search tokens (with camelCase/snake_case splitting)."""
    if not query:
        return []
    cleaned = re.sub(r"(?<=[^\W\d_])['’]s\b", "", query)
    raw_chunks = re.findall(r"[^\W]+", cleaned, flags=re.UNICODE)
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        t = tok.strip().lower()
        if t and t not in seen:
            seen.add(t)
            tokens.append(t)

    for chunk in raw_chunks:
        parts = [p for p in chunk.split("_") if p]
        if not parts:
            continue
        if len(parts) > 1:
            for p in parts:
                split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", p)
                split_camel = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", split_camel)
                for sub in split_camel.split():
                    _add(sub)
        else:
            part = parts[0]
            split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", part)
            split_camel = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", split_camel)
            subs = split_camel.split()
            if len(subs) > 1:
                for sub in subs:
                    _add(sub)
            else:
                _add(part)
    return tokens


def _check_for_secrets(*values: str | None) -> None:
    """Raise MemoryValidationError if any text matches a known secret pattern."""
    for val in values:
        if not val:
            continue
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(val):
                raise MemoryValidationError(
                    f"Refused to store memory: detected potential secret ({label}). "
                    "Never store API keys, tokens, private keys, or credentials in brain memories."
                )


def _validate_limit(limit: Any, max_limit: int = MAX_LIST_LIMIT) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise MemoryValidationError(f"limit must be an integer between 1 and {max_limit}.")
    if limit < 1 or limit > max_limit:
        raise MemoryValidationError(f"limit must be between 1 and {max_limit} (got {limit}).")
    return limit


def _validate_category(category: Any) -> str:
    if not isinstance(category, str) or category not in VALID_CATEGORIES:
        raise MemoryValidationError(
            f"Invalid category {category!r}. Must be one of: {', '.join(VALID_CATEGORIES)}."
        )
    return category


def _normalize_tags(tags: list[str] | tuple[str, ...] | None) -> list[str]:
    if tags is None:
        return []
    if not isinstance(tags, (list, tuple)):
        raise MemoryValidationError("tags must be a list of strings.")
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tags:
        if not isinstance(raw, str):
            raise MemoryValidationError("Each tag must be a string.")
        t = _collapse_ws(raw).lstrip("#").strip()
        if not t:
            continue
        t = t.replace(",", "-").replace("·", "-").replace(")*", ")")
        if len(t) > MAX_TAG_CHARS:
            raise MemoryValidationError(
                f"Tag {t[:30]!r}... exceeds maximum length of {MAX_TAG_CHARS} characters."
            )
        _check_for_secrets(t)
        key = t.lower()
        if key not in seen:
            seen.add(key)
            cleaned.append(t)
    if len(cleaned) > MAX_TAGS:
        raise MemoryValidationError(f"At most {MAX_TAGS} tags are allowed (got {len(cleaned)}).")
    return cleaned


def _format_bullet(rec: "MemoryRecord") -> str:
    """Format a MemoryRecord into a crisp Obsidian-friendly bullet line."""
    date_part = (rec.created_at or _utc_now_iso())[:10]
    meta_parts: list[str] = [date_part]
    if rec.updated_at and rec.created_at and rec.updated_at[:10] != rec.created_at[:10]:
        meta_parts.append(f"updated: {rec.updated_at[:10]}")
    if rec.project:
        meta_parts.append(f"project: {rec.project}")
    if rec.tags:
        meta_parts.append(f"tags: {', '.join(rec.tags)}")
    meta_str = f"*({' · '.join(meta_parts)})*"

    if rec.subject:
        return f"- `[{rec.id}]` **{rec.subject}** {meta_str}: {rec.content}"
    return f"- `[{rec.id}]` {meta_str}: {rec.content}"


def _build_empty_template(updated_at: str | None = None) -> str:
    ts = updated_at or _utc_now_iso()
    lines = [
        "---",
        "title: Brain Memories",
        "type: brain-memories",
        f"updated_at: {ts}",
        "tags: [brain-memories]",
        "---",
        "",
        "# Brain Memories",
        "",
        "<!-- Managed by brain-graph-mcp and synced automatically to graphify-out/brain_memories.db.",
        "     Feel free to edit, delete, or add plain bullet points directly in Obsidian; changes sync automatically. -->",
        "",
    ]
    for cat in VALID_CATEGORIES:
        lines.append(f"## {CATEGORY_HEADINGS[cat]}")
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


@dataclass
class MemoryRecord:
    id: str
    category: str
    subject: str | None
    project: str | None
    tags: list[str]
    content: str
    created_at: str
    updated_at: str
    source: str = "agent"
    line_order: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "subject": self.subject,
            "project": self.project,
            "tags": list(self.tags),
            "content": self.content,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "source": self.source,
        }


@dataclass
class _DocLine:
    raw: str
    record: MemoryRecord | None = None


@dataclass
class _DocSection:
    heading_line: str
    category: str | None
    lines: list[_DocLine] = field(default_factory=list)


@dataclass
class _ParsedDoc:
    frontmatter_lines: list[str] | None
    preamble_lines: list[str]
    sections: list[_DocSection]
    records: list[MemoryRecord]


def _heading_to_category(heading_text: str) -> str | None:
    norm = re.sub(r"[_-]+", " ", heading_text.strip().lower())
    norm = re.sub(r"\s+", " ", norm)
    return _HEADING_TO_CATEGORY.get(norm)


def _parse_meta(meta_str: str | None) -> tuple[str | None, str | None, str | None, list[str]]:
    """Parse `2026-12-04 · updated: 2026-12-05 · project: FDE · tags: a, b`."""
    if not meta_str:
        return None, None, None, []
    created_date: str | None = None
    updated_date: str | None = None
    project: str | None = None
    tags: list[str] = []

    parts = [p.strip() for p in re.split(r"\s*[·|;]\s*", meta_str) if p.strip()]
    for part in parts:
        lower = part.lower()
        if _ISO_DATE_RE.match(part) and created_date is None:
            created_date = part
        elif lower.startswith("updated:"):
            val = part.split(":", 1)[1].strip()
            if val:
                updated_date = val
        elif lower.startswith("project:"):
            val = part.split(":", 1)[1].strip()
            if val:
                project = val
        elif lower.startswith("tags:") or lower.startswith("tag:"):
            raw_tags = part.split(":", 1)[1].strip()
            seen = {t.lower() for t in tags}
            for item in raw_tags.split(","):
                t = item.strip().lstrip("#").strip()
                if t and t.lower() not in seen:
                    seen.add(t.lower())
                    tags.append(t)
    return created_date, updated_date, project, tags


def _parse_markdown(text: str, fallback_ts: str) -> _ParsedDoc:
    """Parse brain/memories.md preserving manual formatting and non-memory content."""
    if text.startswith("\ufeff"):
        text = text[1:]
    raw_lines = text.splitlines()

    idx = 0
    frontmatter_lines: list[str] | None = None
    if raw_lines and raw_lines[0].strip() == "---":
        for j in range(1, len(raw_lines)):
            if raw_lines[j].strip() == "---":
                frontmatter_lines = raw_lines[1:j]
                idx = j + 1
                break

    preamble_lines: list[str] = []
    sections: list[_DocSection] = []
    records: list[MemoryRecord] = []
    seen_ids: set[str] = set()

    current_section: _DocSection | None = None
    in_fence = False
    in_html_comment = False

    for line in raw_lines[idx:]:
        stripped = line.strip()

        # Track fenced code blocks so code examples are never parsed as memories
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            if current_section is None:
                preamble_lines.append(line)
            else:
                current_section.lines.append(_DocLine(raw=line))
            continue

        # Track multi-line HTML comments
        if not in_fence:
            if in_html_comment:
                if "-->" in line:
                    in_html_comment = False
                if current_section is None:
                    preamble_lines.append(line)
                else:
                    current_section.lines.append(_DocLine(raw=line))
                continue
            if stripped.startswith("<!--"):
                if "-->" not in stripped[4:]:
                    in_html_comment = True
                if current_section is None:
                    preamble_lines.append(line)
                else:
                    current_section.lines.append(_DocLine(raw=line))
                continue

        if not in_fence:
            m_head = _HEADING_L2_RE.match(line)
            if m_head:
                cat = _heading_to_category(m_head.group(1))
                current_section = _DocSection(heading_line=line, category=cat)
                sections.append(current_section)
                continue

        # Only parse bullet lines outside fences/comments
        parsed_rec: MemoryRecord | None = None
        if not in_fence and not in_html_comment and not _HR_RE.match(line):
            section_cat = current_section.category if (current_section and current_section.category) else "fact"

            m_struct = _STRUCTURED_BULLET_RE.match(line)
            if m_struct:
                mem_id = m_struct.group("id")
                if mem_id in seen_ids:
                    # Disambiguate accidental duplicate manual copy-paste in Obsidian
                    suffix = 2
                    while f"{mem_id}_{suffix}" in seen_ids:
                        suffix += 1
                    mem_id = f"{mem_id}_{suffix}"
                seen_ids.add(mem_id)

                subj = (m_struct.group("subject") or "").strip() or None
                created_date, updated_date, project, tags = _parse_meta(m_struct.group("meta"))
                content = m_struct.group("content").strip()
                created_at = created_date or fallback_ts
                updated_at = updated_date or created_at
                source = "obsidian" if mem_id.startswith("mem_obs_") else "agent"

                parsed_rec = MemoryRecord(
                    id=mem_id,
                    category=section_cat,
                    subject=subj,
                    project=project,
                    tags=tags,
                    content=content,
                    created_at=created_at,
                    updated_at=updated_at,
                    source=source,
                    line_order=len(records),
                )
            else:
                m_plain = _PLAIN_BULLET_RE.match(line)
                if m_plain:
                    body = m_plain.group("body").strip()
                    if body:
                        subj = None
                        content = body
                        m_bold = _PLAIN_BOLD_SUBJECT_RE.match(body)
                        if m_bold:
                            subj = m_bold.group("subject").strip() or None
                            content = m_bold.group("content").strip()

                        # Extract standalone inline #tags without mutating user content
                        inline_tags: list[str] = []
                        seen_t: set[str] = set()
                        for t in _INLINE_HASHTAG_RE.findall(body):
                            tl = t.lower()
                            if tl not in seen_t:
                                seen_t.add(tl)
                                inline_tags.append(t)

                        norm_key = f"{section_cat}\0{_collapse_ws(body)}"
                        digest = hashlib.sha256(norm_key.encode("utf-8")).hexdigest()[:8]
                        mem_id = f"mem_obs_{digest}"
                        occ = 1
                        while mem_id in seen_ids:
                            occ += 1
                            digest2 = hashlib.sha256(
                                f"{norm_key}\0{occ}".encode("utf-8")
                            ).hexdigest()[:8]
                            mem_id = f"mem_obs_{digest2}"
                        seen_ids.add(mem_id)

                        parsed_rec = MemoryRecord(
                            id=mem_id,
                            category=section_cat,
                            subject=subj,
                            project=None,
                            tags=inline_tags[:MAX_TAGS],
                            content=content,
                            created_at=fallback_ts,
                            updated_at=fallback_ts,
                            source="obsidian",
                            line_order=len(records),
                        )

        if parsed_rec is not None:
            records.append(parsed_rec)
            if current_section is None:
                # Bullet placed before any ## heading: keep in preamble-attached implicit section
                current_section = _DocSection(
                    heading_line=f"## {CATEGORY_HEADINGS['fact']}",
                    category="fact",
                )
                sections.append(current_section)
            current_section.lines.append(_DocLine(raw=line, record=parsed_rec))
        else:
            if current_section is None:
                preamble_lines.append(line)
            else:
                current_section.lines.append(_DocLine(raw=line))

    return _ParsedDoc(
        frontmatter_lines=frontmatter_lines,
        preamble_lines=preamble_lines,
        sections=sections,
        records=records,
    )


def _render_markdown(doc: _ParsedDoc, updated_at: str) -> str:
    """Serialize a _ParsedDoc back to Markdown while preserving untouched lines."""
    out: list[str] = []

    if doc.frontmatter_lines is not None:
        fm = list(doc.frontmatter_lines)
        updated_replaced = False
        has_type = False
        for i, line in enumerate(fm):
            stripped = line.strip()
            if stripped.startswith("updated_at:"):
                fm[i] = f"updated_at: {updated_at}"
                updated_replaced = True
            elif stripped.startswith("type:"):
                has_type = True
        if not has_type:
            fm.insert(0, "type: brain-memories")
        if not updated_replaced:
            fm.append(f"updated_at: {updated_at}")
        out.append("---")
        out.extend(fm)
        out.append("---")
    else:
        out.extend(
            [
                "---",
                "title: Brain Memories",
                "type: brain-memories",
                f"updated_at: {updated_at}",
                "tags: [brain-memories]",
                "---",
            ]
        )

    if doc.preamble_lines:
        out.extend(doc.preamble_lines)
    else:
        out.extend(
            [
                "",
                "# Brain Memories",
                "",
                "<!-- Managed by brain-graph-mcp and synced automatically to graphify-out/brain_memories.db.",
                "     Feel free to edit, delete, or add plain bullet points directly in Obsidian; changes sync automatically. -->",
                "",
            ]
        )

    for sec in doc.sections:
        if out and out[-1] != "":
            out.append("")
        out.append(sec.heading_line)
        for dl in sec.lines:
            out.append(dl.raw)

    return "\n".join(out).rstrip("\n") + "\n"


def _atomic_write_text(path: Path, content: str) -> os.stat_result:
    """Atomically write UTF-8 text to path via temp file in same directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    try:
        existing_mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        existing_mode = 0o644

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, existing_mode)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return path.stat()


def resolve_memory_paths(
    md_path: str | Path | None = None,
    db_path: str | Path | None = None,
    config: BrainGraphConfig | None = None,
) -> tuple[Path, Path]:
    """Resolve (md_path, db_path) from args -> env vars -> config/defaults.

    If a custom md_path is configured without an explicit db_path or
    BRAIN_MEMORIES_DB env var, the shadow DB defaults to a sibling
    `brain_memories.db` next to that markdown file so tests never touch the
    production index.
    """
    cfg = config or resolve_config()
    md_explicit = False
    if md_path is not None and str(md_path).strip():
        resolved_md = Path(md_path).expanduser().resolve()
        md_explicit = True
    else:
        env_md = os.environ.get(ENV_MEMORIES_MD, "").strip()
        if env_md:
            resolved_md = Path(env_md).expanduser().resolve()
            md_explicit = True
        else:
            resolved_md = cfg.memories_md

    default_md = (
        (cfg.obsidian_vault / "memories.md").resolve()
        if cfg.obsidian_vault is not None
        else (cfg.workspace / "memories.md").resolve()
    )

    if db_path is not None and str(db_path).strip():
        resolved_db = Path(db_path).expanduser().resolve()
    else:
        env_db = os.environ.get(ENV_MEMORIES_DB, "").strip()
        if env_db:
            resolved_db = Path(env_db).expanduser().resolve()
        elif md_explicit and resolved_md != default_md:
            resolved_db = resolved_md.parent / "brain_memories.db"
        else:
            resolved_db = cfg.memories_db

    return resolved_md, resolved_db


def format_memories_md(
    items: list[dict[str, Any]],
    title: str = "Saved Brain Memories",
) -> str:
    """Format a list of memory dicts as concise, Obsidian-friendly Markdown."""
    lines: list[str] = [f"# {title}", ""]
    if not items:
        lines.append("_No saved memories found._")
        return "\n".join(lines) + "\n"

    count = len(items)
    noun = "memory" if count == 1 else "memories"
    lines.append(f"_{count} {noun}_")
    lines.append("")

    for item in items:
        mem_id = item.get("id", "")
        category = item.get("category", "fact")
        subject = item.get("subject")
        project = item.get("project")
        tags = item.get("tags") or []
        content = item.get("content", "")
        created = str(item.get("created_at") or "")[:10]
        updated = str(item.get("updated_at") or "")[:10]

        meta_parts: list[str] = []
        if created:
            meta_parts.append(created)
        if updated and updated != created:
            meta_parts.append(f"updated: {updated}")
        if project:
            meta_parts.append(f"project: {project}")
        if tags:
            meta_parts.append(f"tags: {', '.join(tags)}")
        meta_str = f" *({' · '.join(meta_parts)})*" if meta_parts else ""

        header = f"**[{category}] {subject}**" if subject else f"**[{category}]**"
        lines.append(f"- `[{mem_id}]` {header}{meta_str}: {content}")

    return "\n".join(lines) + "\n"


class MemoryStore:
    """Obsidian-backed persistent memory store with shadow SQLite FTS5 index."""

    format_memories_md = staticmethod(format_memories_md)

    def __init__(
        self,
        md_path: str | Path | None = None,
        db_path: str | Path | None = None,
        *,
        config: BrainGraphConfig | None = None,
    ) -> None:
        self.md_path, self.db_path = resolve_memory_paths(md_path, db_path, config=config)
        self.lock_path = self.db_path.parent / "brain_memories.lock"

    def close(self) -> None:
        """No-op hook for context-manager parity with BrainGraphDB."""

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    @contextlib.contextmanager
    def _write_lock(self) -> Iterator[None]:
        """Acquire an exclusive advisory flock on brain_memories.lock."""
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def _open_db_ro(self) -> sqlite3.Connection | None:
        if not self.db_path.exists():
            return None
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 2000")
        return conn

    def _read_db_meta(self) -> dict[str, str]:
        try:
            conn = self._open_db_ro()
        except sqlite3.Error:
            return {}
        if conn is None:
            return {}
        try:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            return {r["key"]: r["value"] for r in rows}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def _read_existing_db_records(self) -> dict[str, dict[str, Any]]:
        try:
            conn = self._open_db_ro()
        except sqlite3.Error:
            return {}
        if conn is None:
            return {}
        try:
            rows = conn.execute(
                "SELECT id, category, subject, project, tags_json, content, "
                "created_at, updated_at, source FROM memories"
            ).fetchall()
            return {r["id"]: dict(r) for r in rows}
        except sqlite3.Error:
            return {}
        finally:
            conn.close()

    def _needs_sync(self, st: os.stat_result | None, meta: dict[str, str]) -> bool:
        if not self.db_path.exists():
            return True
        if meta.get("schema_version") != SCHEMA_VERSION:
            return True
        if st is None:
            # Markdown file does not exist: need sync if DB still thinks it existed
            return meta.get("md_exists") != "0"
        if meta.get("md_exists") != "1":
            return True
        if (
            meta.get("md_mtime_ns") != str(st.st_mtime_ns)
            or meta.get("md_size") != str(st.st_size)
            or meta.get("md_ino") != str(st.st_ino)
        ):
            return True
        # Guard against same-size rapid in-place writes on coarse-mtime filesystems
        if abs(time.time_ns() - st.st_mtime_ns) < 1_500_000_000:
            try:
                digest = hashlib.sha256(self.md_path.read_bytes()).hexdigest()
                if meta.get("md_sha256") != digest:
                    return True
            except OSError:
                return True
        return False

    def _write_shadow_db(
        self,
        records: list[MemoryRecord],
        st: os.stat_result | None,
        md_sha256: str,
        synced_at: str,
    ) -> None:
        """Atomically rebuild brain_memories.db via temp file + 0o600 + os.replace."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{self.db_path.name}.",
            suffix=".tmp",
            dir=str(self.db_path.parent),
        )
        os.close(fd)
        tmp_path = Path(tmp_name)

        try:
            os.chmod(tmp_path, 0o600)
            conn = sqlite3.connect(str(tmp_path))
            try:
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.executescript(
                    """
                    CREATE TABLE meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    );

                    CREATE TABLE memories (
                        id TEXT PRIMARY KEY,
                        category TEXT NOT NULL,
                        subject TEXT,
                        project TEXT,
                        project_norm TEXT NOT NULL,
                        tags_json TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        source TEXT NOT NULL,
                        line_order INTEGER NOT NULL
                    );

                    CREATE INDEX idx_memories_category ON memories(category);
                    CREATE INDEX idx_memories_project_norm ON memories(project_norm);
                    CREATE INDEX idx_memories_order
                        ON memories(updated_at DESC, created_at DESC, line_order ASC);

                    CREATE VIRTUAL TABLE memories_fts USING fts5(
                        id UNINDEXED,
                        category,
                        subject,
                        project,
                        tags,
                        content,
                        expanded_tokens,
                        tokenize='porter unicode61'
                    );
                    """
                )

                for order_idx, rec in enumerate(records):
                    tags_json = json.dumps(rec.tags, ensure_ascii=False)
                    tags_str = " ".join(rec.tags)
                    expanded = expand_identifier_tokens(
                        " ".join(
                            part
                            for part in (rec.subject, rec.project, tags_str, rec.content)
                            if part
                        )
                    )
                    conn.execute(
                        """
                        INSERT INTO memories (
                            id, category, subject, project, project_norm,
                            tags_json, content, created_at, updated_at, source, line_order
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rec.id,
                            rec.category,
                            rec.subject,
                            rec.project,
                            _norm_project(rec.project),
                            tags_json,
                            rec.content,
                            rec.created_at,
                            rec.updated_at,
                            rec.source,
                            order_idx,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO memories_fts (
                            id, category, subject, project, tags, content, expanded_tokens
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            rec.id,
                            rec.category,
                            rec.subject or "",
                            rec.project or "",
                            tags_str,
                            rec.content,
                            expanded,
                        ),
                    )

                meta_items = [
                    ("schema_version", SCHEMA_VERSION),
                    ("md_path", str(self.md_path)),
                    ("md_exists", "1" if st is not None else "0"),
                    ("md_mtime_ns", str(st.st_mtime_ns) if st is not None else "0"),
                    ("md_size", str(st.st_size) if st is not None else "0"),
                    ("md_ino", str(st.st_ino) if st is not None else "0"),
                    ("md_sha256", md_sha256),
                    ("last_synced", synced_at),
                    ("record_count", str(len(records))),
                ]
                conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", meta_items)
                conn.commit()
            finally:
                conn.close()

            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.db_path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

    def _sync_unlocked(
        self,
        *,
        force: bool = False,
        override_timestamps: dict[str, tuple[str, str, str]] | None = None,
    ) -> dict[str, Any]:
        """Sync brain_memories.db from memories.md (caller holds _write_lock)."""
        st: os.stat_result | None
        try:
            st = self.md_path.stat()
        except FileNotFoundError:
            st = None

        meta = self._read_db_meta()
        if not force and not self._needs_sync(st, meta):
            return {
                "synced": False,
                "count": int(meta.get("record_count", "0")),
                "last_synced": meta.get("last_synced"),
            }

        existing = self._read_existing_db_records()
        synced_at = _utc_now_iso()

        if st is None:
            self._write_shadow_db([], None, "", synced_at)
            return {"synced": True, "count": 0, "last_synced": synced_at}

        raw_bytes = self.md_path.read_bytes()
        md_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        text = raw_bytes.decode("utf-8", errors="replace")
        fallback_ts = _mtime_to_iso(st.st_mtime_ns)
        parsed = _parse_markdown(text, fallback_ts=fallback_ts)

        reconciled: list[MemoryRecord] = []
        for rec in parsed.records:
            if override_timestamps and rec.id in override_timestamps:
                c_at, u_at, src = override_timestamps[rec.id]
                rec.created_at = c_at
                rec.updated_at = u_at
                rec.source = src
            elif rec.id in existing:
                prev = existing[rec.id]
                prev_tags = json.loads(prev["tags_json"])
                same_body = (
                    prev["category"] == rec.category
                    and prev["subject"] == rec.subject
                    and prev["project"] == rec.project
                    and prev_tags == rec.tags
                    and prev["content"] == rec.content
                )
                if same_body:
                    rec.created_at = prev["created_at"]
                    rec.updated_at = prev["updated_at"]
                    rec.source = prev["source"]
                else:
                    # Externally edited in Obsidian: keep created_at, bump updated_at
                    rec.created_at = prev["created_at"]
                    rec.updated_at = fallback_ts
                    rec.source = "obsidian" if rec.id.startswith("mem_obs_") else prev["source"]
            reconciled.append(rec)

        self._write_shadow_db(reconciled, st, md_sha256, synced_at)
        return {"synced": True, "count": len(reconciled), "last_synced": synced_at}

    def sync(self, force: bool = False) -> dict[str, Any]:
        """Ensure brain_memories.db reflects the current contents of memories.md."""
        if not force:
            try:
                st: os.stat_result | None = self.md_path.stat()
            except FileNotFoundError:
                st = None
            meta = self._read_db_meta()
            if not self._needs_sync(st, meta):
                return {
                    "synced": False,
                    "count": int(meta.get("record_count", "0")),
                    "last_synced": meta.get("last_synced"),
                }

        with self._write_lock():
            return self._sync_unlocked(force=force)

    def init_memories_file(self) -> bool:
        """Create the clean empty Obsidian template if missing and sync the shadow DB."""
        with self._write_lock():
            created = False
            if not self.md_path.exists():
                _atomic_write_text(self.md_path, _build_empty_template())
                created = True
            self._sync_unlocked(force=True)
            return created

    def _generate_id(self, existing_ids: set[str], now: datetime) -> str:
        date_tag = now.strftime("%Y%m%d")
        for _ in range(32):
            candidate = f"mem_{date_tag}_{secrets.token_hex(3)}"
            if candidate not in existing_ids:
                return candidate
        return f"mem_{date_tag}_{secrets.token_hex(6)}"

    def _find_or_create_section(self, doc: _ParsedDoc, category: str) -> _DocSection:
        for sec in doc.sections:
            if sec.category == category:
                return sec
        sec = _DocSection(heading_line=f"## {CATEGORY_HEADINGS[category]}", category=category)
        doc.sections.append(sec)
        return sec

    def _insert_into_section(self, sec: _DocSection, rec: MemoryRecord) -> None:
        bullet = _format_bullet(rec)
        # Insert newest-first right below the section heading (after any leading HTML comments)
        insert_pos = 0
        in_comment = False
        while insert_pos < len(sec.lines):
            dl = sec.lines[insert_pos]
            if dl.record is not None:
                break
            stripped = dl.raw.strip()
            if in_comment:
                insert_pos += 1
                if "-->" in stripped:
                    in_comment = False
                continue
            if stripped.startswith("<!--"):
                insert_pos += 1
                if "-->" not in stripped[4:]:
                    in_comment = True
                continue
            break
        sec.lines.insert(insert_pos, _DocLine(raw=bullet, record=rec))

    def _remove_record_from_doc(self, doc: _ParsedDoc, target_id: str) -> MemoryRecord | None:
        for sec in doc.sections:
            for i, dl in enumerate(sec.lines):
                if dl.record is not None and dl.record.id == target_id:
                    removed = dl.record
                    sec.lines.pop(i)
                    return removed
        return None

    def remember(
        self,
        content: str,
        category: str = "fact",
        subject: str | None = None,
        project: str | None = None,
        tags: list[str] | None = None,
        memory_id: str | None = None,
        supersedes: str | None = None,
    ) -> dict[str, Any]:
        """Create, update, or supersede a durable memory in memories.md and FTS5."""
        cat = _validate_category(category)

        if not isinstance(content, str):
            raise MemoryValidationError("content must be a string.")
        clean_content = _collapse_ws(content)
        if not clean_content:
            raise MemoryValidationError("content must be a non-empty string (1–2000 characters).")
        if len(clean_content) > MAX_CONTENT_CHARS:
            raise MemoryValidationError(
                f"content exceeds maximum length of {MAX_CONTENT_CHARS} characters "
                f"(got {len(clean_content)})."
            )

        clean_subject: str | None = None
        if subject is not None:
            if not isinstance(subject, str):
                raise MemoryValidationError("subject must be a string or None.")
            subj = _collapse_ws(subject).replace("**", "*")
            if len(subj) > MAX_SUBJECT_CHARS:
                raise MemoryValidationError(
                    f"subject exceeds maximum length of {MAX_SUBJECT_CHARS} characters "
                    f"(got {len(subj)})."
                )
            clean_subject = subj or None

        clean_project: str | None = None
        if project is not None:
            if not isinstance(project, str):
                raise MemoryValidationError("project must be a string or None.")
            proj = _collapse_ws(project).replace("·", "-").replace(")*", ")")
            if len(proj) > MAX_PROJECT_CHARS:
                raise MemoryValidationError(
                    f"project exceeds maximum length of {MAX_PROJECT_CHARS} characters "
                    f"(got {len(proj)})."
                )
            clean_project = proj or None

        clean_tags = _normalize_tags(tags)

        if memory_id is not None:
            if not isinstance(memory_id, str) or not memory_id.strip():
                raise MemoryValidationError("memory_id must be a non-empty string.")
            memory_id = memory_id.strip()

        if supersedes is not None:
            if not isinstance(supersedes, str) or not supersedes.strip():
                raise MemoryValidationError("supersedes must be a non-empty string.")
            supersedes = supersedes.strip()

        if memory_id and supersedes:
            raise MemoryValidationError(
                "Specify either memory_id (to update in place) or supersedes (to replace), not both."
            )

        # Critical secret guardrail before touching disk
        _check_for_secrets(clean_content, clean_subject, clean_project)

        with self._write_lock():
            if not self.md_path.exists():
                _atomic_write_text(self.md_path, _build_empty_template())

            # First sync any external Obsidian edits so DB timestamps stay accurate
            self._sync_unlocked()
            existing_db = self._read_existing_db_records()

            st = self.md_path.stat()
            raw_text = self.md_path.read_text(encoding="utf-8", errors="replace")
            doc = _parse_markdown(raw_text, fallback_ts=_mtime_to_iso(st.st_mtime_ns))
            existing_ids = {r.id for r in doc.records}

            now_dt = datetime.now(timezone.utc)
            now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

            if memory_id:
                found_sec: _DocSection | None = None
                found_idx = -1
                old_rec: MemoryRecord | None = None
                for sec in doc.sections:
                    for i, dl in enumerate(sec.lines):
                        if dl.record is not None and dl.record.id == memory_id:
                            found_sec = sec
                            found_idx = i
                            old_rec = dl.record
                            break
                    if old_rec is not None:
                        break
                if old_rec is None or found_sec is None:
                    raise MemoryValidationError(f"Memory ID not found: {memory_id}")

                prev_created = (
                    existing_db[memory_id]["created_at"]
                    if memory_id in existing_db
                    else old_rec.created_at
                )
                updated_rec = MemoryRecord(
                    id=memory_id,
                    category=cat,
                    subject=clean_subject,
                    project=clean_project,
                    tags=clean_tags,
                    content=clean_content,
                    created_at=prev_created,
                    updated_at=now_iso,
                    source="agent",
                )
                if found_sec.category == cat:
                    found_sec.lines[found_idx] = _DocLine(
                        raw=_format_bullet(updated_rec), record=updated_rec
                    )
                else:
                    found_sec.lines.pop(found_idx)
                    target_sec = self._find_or_create_section(doc, cat)
                    self._insert_into_section(target_sec, updated_rec)

                rendered = _render_markdown(doc, updated_at=now_iso)
                _atomic_write_text(self.md_path, rendered)
                self._sync_unlocked(
                    force=True,
                    override_timestamps={
                        updated_rec.id: (updated_rec.created_at, updated_rec.updated_at, "agent")
                    },
                )
                return {"action": "updated", "memory": updated_rec.to_dict()}

            if supersedes:
                removed = self._remove_record_from_doc(doc, supersedes)
                if removed is None:
                    raise MemoryValidationError(f"Superseded memory ID not found: {supersedes}")
                new_id = self._generate_id(existing_ids, now_dt)
                new_rec = MemoryRecord(
                    id=new_id,
                    category=cat,
                    subject=clean_subject,
                    project=clean_project,
                    tags=clean_tags,
                    content=clean_content,
                    created_at=now_iso,
                    updated_at=now_iso,
                    source="agent",
                )
                target_sec = self._find_or_create_section(doc, cat)
                self._insert_into_section(target_sec, new_rec)

                rendered = _render_markdown(doc, updated_at=now_iso)
                _atomic_write_text(self.md_path, rendered)
                self._sync_unlocked(
                    force=True,
                    override_timestamps={new_rec.id: (now_iso, now_iso, "agent")},
                )
                return {
                    "action": "superseded",
                    "superseded_id": supersedes,
                    "memory": new_rec.to_dict(),
                }

            new_id = self._generate_id(existing_ids, now_dt)
            new_rec = MemoryRecord(
                id=new_id,
                category=cat,
                subject=clean_subject,
                project=clean_project,
                tags=clean_tags,
                content=clean_content,
                created_at=now_iso,
                updated_at=now_iso,
                source="agent",
            )
            target_sec = self._find_or_create_section(doc, cat)
            self._insert_into_section(target_sec, new_rec)

            rendered = _render_markdown(doc, updated_at=now_iso)
            _atomic_write_text(self.md_path, rendered)
            self._sync_unlocked(
                force=True,
                override_timestamps={new_rec.id: (now_iso, now_iso, "agent")},
            )
            return {"action": "created", "memory": new_rec.to_dict()}

    def forget(self, memory_id: str) -> dict[str, Any]:
        """Remove a memory by ID from memories.md and update the FTS5 index."""
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise MemoryValidationError("memory_id must be a non-empty string.")
        target_id = memory_id.strip()

        with self._write_lock():
            if not self.md_path.exists():
                raise MemoryValidationError(f"Memory ID not found: {target_id}")

            self._sync_unlocked()
            existing_db = self._read_existing_db_records()

            st = self.md_path.stat()
            raw_text = self.md_path.read_text(encoding="utf-8", errors="replace")
            doc = _parse_markdown(raw_text, fallback_ts=_mtime_to_iso(st.st_mtime_ns))

            removed = self._remove_record_from_doc(doc, target_id)
            if removed is None:
                raise MemoryValidationError(f"Memory ID not found: {target_id}")

            if target_id in existing_db:
                prev = existing_db[target_id]
                removed.created_at = prev["created_at"]
                removed.updated_at = prev["updated_at"]
                removed.source = prev["source"]

            now_iso = _utc_now_iso()
            rendered = _render_markdown(doc, updated_at=now_iso)
            _atomic_write_text(self.md_path, rendered)
            self._sync_unlocked(force=True)

            return {
                "action": "forgotten",
                "memory_id": target_id,
                "removed": removed.to_dict(),
            }

    @staticmethod
    def _row_to_memory(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "category": row["category"],
            "subject": row["subject"],
            "project": row["project"],
            "tags": json.loads(row["tags_json"]),
            "content": row["content"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "source": row["source"],
        }

    def list_memories(
        self,
        category: str | None = None,
        project: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return newest-first saved memories after syncing from memories.md."""
        lim = _validate_limit(limit, MAX_LIST_LIMIT)
        cat = _validate_category(category) if category is not None else None
        proj_norm = _norm_project(project) if project is not None and project.strip() else None

        self.sync()
        conn = self._open_db_ro()
        if conn is None:
            return []
        try:
            clauses: list[str] = []
            params: list[Any] = []
            if cat is not None:
                clauses.append("category = ?")
                params.append(cat)
            if proj_norm is not None:
                clauses.append("project_norm = ?")
                params.append(proj_norm)

            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(lim)
            rows = conn.execute(
                f"""
                SELECT id, category, subject, project, tags_json, content,
                       created_at, updated_at, source
                FROM memories
                {where}
                ORDER BY updated_at DESC, created_at DESC, line_order ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]
        finally:
            conn.close()

    def search(
        self,
        query: str,
        category: str | None = None,
        project: str | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        """Search persistent memories via weighted FTS5 BM25 + LIKE fallback."""
        lim = _validate_limit(limit, MAX_LIST_LIMIT)
        cat = _validate_category(category) if category is not None else None
        proj_norm = _norm_project(project) if project is not None and project.strip() else None

        if not isinstance(query, str) or not query.strip():
            return []

        self.sync()
        conn = self._open_db_ro()
        if conn is None:
            return []

        try:
            filter_clauses: list[str] = []
            filter_params: list[Any] = []
            if cat is not None:
                filter_clauses.append("m.category = ?")
                filter_params.append(cat)
            if proj_norm is not None:
                filter_clauses.append("m.project_norm = ?")
                filter_params.append(proj_norm)
            extra_where = (" AND " + " AND ".join(filter_clauses)) if filter_clauses else ""

            tokens = sanitize_fts_tokens(query)
            results: list[dict[str, Any]] = []
            seen_ids: set[str] = set()

            if tokens:
                quoted = ['"' + t.replace('"', '""') + '"' for t in tokens]
                fts_queries = [" AND ".join(quoted)]
                if len(quoted) > 1:
                    fts_queries.append(" OR ".join(quoted))

                for fts_q in fts_queries:
                    if len(results) >= lim:
                        break
                    remaining = lim - len(results)
                    sql = f"""
                        SELECT m.id, m.category, m.subject, m.project, m.tags_json,
                               m.content, m.created_at, m.updated_at, m.source
                        FROM memories_fts f
                        JOIN memories m ON m.id = f.id
                        WHERE memories_fts MATCH ?{extra_where}
                        ORDER BY bm25(memories_fts, 0.0, 1.0, 8.0, 3.0, 4.0, 5.0, 4.0) ASC,
                                 m.updated_at DESC, m.line_order ASC
                        LIMIT ?
                    """
                    try:
                        rows = conn.execute(sql, [fts_q, *filter_params, lim + len(seen_ids)]).fetchall()
                    except sqlite3.Error:
                        rows = []
                    for r in rows:
                        if r["id"] not in seen_ids:
                            seen_ids.add(r["id"])
                            results.append(self._row_to_memory(r))
                            if len(results) >= lim:
                                break

            # Safe LIKE fallback (ESCAPE '\') when FTS5 yields 0 hits
            if not results:
                like_terms = tokens if tokens else [query.strip().lower()]
                like_clauses: list[str] = []
                like_params: list[Any] = []
                for term in like_terms[:6]:
                    pat = f"%{_escape_like(term)}%"
                    like_clauses.append(
                        "("
                        "LOWER(COALESCE(m.subject, '')) LIKE ? ESCAPE '\\' OR "
                        "LOWER(COALESCE(m.project, '')) LIKE ? ESCAPE '\\' OR "
                        "LOWER(m.tags_json) LIKE ? ESCAPE '\\' OR "
                        "LOWER(m.content) LIKE ? ESCAPE '\\'"
                        ")"
                    )
                    like_params.extend([pat, pat, pat, pat])

                like_sql = f"""
                    SELECT m.id, m.category, m.subject, m.project, m.tags_json,
                           m.content, m.created_at, m.updated_at, m.source
                    FROM memories m
                    WHERE ({' OR '.join(like_clauses)}){extra_where}
                    ORDER BY m.updated_at DESC, m.created_at DESC, m.line_order ASC
                    LIMIT ?
                """
                rows = conn.execute(like_sql, [*like_params, *filter_params, lim]).fetchall()
                for r in rows:
                    if r["id"] not in seen_ids:
                        seen_ids.add(r["id"])
                        results.append(self._row_to_memory(r))

            return results[:lim]
        finally:
            conn.close()

    def stats(self) -> dict[str, Any]:
        """Return summary statistics for the memory store."""
        self.sync()
        by_category = {cat: 0 for cat in VALID_CATEGORIES}
        total = 0
        last_synced: str | None = None

        conn = self._open_db_ro()
        if conn is not None:
            try:
                rows = conn.execute(
                    "SELECT category, COUNT(*) AS cnt FROM memories GROUP BY category"
                ).fetchall()
                for r in rows:
                    cat = r["category"]
                    cnt = int(r["cnt"])
                    total += cnt
                    by_category[cat] = by_category.get(cat, 0) + cnt
                meta_row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'last_synced'"
                ).fetchone()
                if meta_row:
                    last_synced = meta_row["value"]
            finally:
                conn.close()

        return {
            "total": total,
            "by_category": by_category,
            "md_path": str(self.md_path),
            "db_path": str(self.db_path),
            "md_exists": self.md_path.exists(),
            "last_synced": last_synced,
        }


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage Obsidian-synced persistent memories for the LLM Brain."
    )
    parser.add_argument("--md", dest="md_path", default=None, help="Path to memories.md")
    parser.add_argument("--db", dest="db_path", default=None, help="Path to brain_memories.db")
    parser.add_argument("--format", choices=("md", "json"), default="md")

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize empty memories.md template and sync DB")
    p_init.set_defaults(command="init")

    p_sync = sub.add_parser("sync", help="Force sync brain_memories.db from memories.md")
    p_sync.add_argument("--force", action="store_true")

    p_stats = sub.add_parser("stats", help="Show memory counts and sync status")
    p_stats.set_defaults(command="stats")

    p_list = sub.add_parser("list", help="List saved memories")
    p_list.add_argument("--category", choices=VALID_CATEGORIES, default=None)
    p_list.add_argument("--project", default=None)
    p_list.add_argument("--limit", type=int, default=50)

    p_search = sub.add_parser("search", help="Search saved memories")
    p_search.add_argument("query")
    p_search.add_argument("--category", choices=VALID_CATEGORIES, default=None)
    p_search.add_argument("--project", default=None)
    p_search.add_argument("--limit", type=int, default=15)

    p_rem = sub.add_parser("remember", help="Create, update, or supersede a memory")
    p_rem.add_argument("content")
    p_rem.add_argument("--category", choices=VALID_CATEGORIES, default="fact")
    p_rem.add_argument("--subject", default=None)
    p_rem.add_argument("--project", default=None)
    p_rem.add_argument("--tags", nargs="*", default=None)
    p_rem.add_argument("--id", dest="memory_id", default=None)
    p_rem.add_argument("--supersedes", default=None)

    p_fgt = sub.add_parser("forget", help="Delete a memory by ID")
    p_fgt.add_argument("memory_id")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli()
    args = parser.parse_args(argv)
    store = MemoryStore(md_path=args.md_path, db_path=args.db_path)

    try:
        if args.command == "init":
            created = store.init_memories_file()
            out = {"created": created, **store.stats()}
            print(json.dumps(out, indent=2))
            return 0
        if args.command == "sync":
            out = store.sync(force=args.force)
            print(json.dumps(out, indent=2))
            return 0
        if args.command == "stats":
            out = store.stats()
            print(json.dumps(out, indent=2))
            return 0
        if args.command == "list":
            items = store.list_memories(
                category=args.category, project=args.project, limit=args.limit
            )
            if args.format == "json":
                print(json.dumps(items, indent=2, ensure_ascii=False))
            else:
                print(format_memories_md(items))
            return 0
        if args.command == "search":
            items = store.search(
                args.query, category=args.category, project=args.project, limit=args.limit
            )
            if args.format == "json":
                print(json.dumps(items, indent=2, ensure_ascii=False))
            else:
                print(format_memories_md(items, title=f"Memory Search: {args.query}"))
            return 0
        if args.command == "remember":
            res = store.remember(
                content=args.content,
                category=args.category,
                subject=args.subject,
                project=args.project,
                tags=args.tags,
                memory_id=args.memory_id,
                supersedes=args.supersedes,
            )
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        if args.command == "forget":
            res = store.forget(args.memory_id)
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
    except MemoryValidationError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
