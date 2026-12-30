"""On-demand hybrid (FTS5 BM25 + OpenAI embeddings RRF) search engine for an Obsidian vault."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path, PurePosixPath
from .speciality_privacy import (POLICY_VERSION, allowed_source, generated, generated_link_targets,
                                reserved_path, restricted_link, without_generated_links)
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote, unquote

import httpx
import numpy as np
import yaml

from .config import data_dir
from .secrets import SecretStore

DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
DEFAULT_DB_FILENAME = "vault_rag.db"
OPENAI_EMBEDDINGS_URL = "https://api.openai.com/v1/embeddings"

SCHEMA_VERSION = "1"
METADATA_SCHEMA_VERSION = "2"
EMBED_BATCH_SIZE = 64
MAX_EMBED_INPUT_CHARS = 6000
MAX_CHUNK_CHARS = 1000
CHUNK_OVERLAP_CHARS = 120
MAX_SNIPPET_CHARS = 450

RRF_K = 60
RRF_WEIGHT_LEXICAL = 1.0
RRF_WEIGHT_SEMANTIC = 1.15
RRF_CANDIDATE_POOL = 30
MAX_CHUNKS_PER_NOTE = 2

_IGNORED_DIR_NAMES = frozenset({"node_modules"})
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_INLINE_CODE_SPAN_RE = re.compile(r"(`+)(?!`)(.+?)(?<!`)\1")
_INLINE_TAG_RE = re.compile(r"(?:^|[\s(\[{,;:])#([\wÀ-ÖØ-öø-ÿ][\wÀ-ÖØ-öø-ÿ/-]*)", re.UNICODE)
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_WIKILINK_RE = re.compile(r"(!)?\[\[([^\[\]\n]+)\]\]")
_MARKDOWN_LINK_RE = re.compile(r"(!)?\[([^\[\]\n]*)\]\(([^)\n]+)\)")
_URI_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_ISO_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:$|[\sT].*)")
_DMY_DATE_RE = re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})(?:$|[\sT].*)")

_CREATED_DATE_KEYS = (
    "created",
    "created_at",
    "creation_date",
    "date",
    "data",
    "criado",
    "criado_em",
)

_MODIFIED_DATE_KEYS = (
    "updated",
    "updated_at",
    "modified",
    "modified_at",
    "atualizado_em",
)

_NON_NOTE_EXTENSIONS = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".bmp",
        ".ico",
        ".tiff",
        ".heic",
        ".pdf",
        ".mp3",
        ".mp4",
        ".wav",
        ".ogg",
        ".m4a",
        ".webm",
        ".mov",
        ".avi",
        ".mkv",
        ".csv",
        ".xlsx",
        ".xls",
        ".doc",
        ".docx",
        ".ppt",
        ".pptx",
        ".zip",
        ".tar",
        ".gz",
        ".7z",
        ".rar",
        ".epub",
    }
)

EmbedFn = Callable[[list[str]], Sequence[Sequence[float] | np.ndarray]]


def default_vault_rag_db_path() -> Path:
    """Return the default SQLite path inside Brain-Scrap's AppData directory."""
    return data_dir() / DEFAULT_DB_FILENAME


def build_obsidian_uri(vault_name: str, rel_path: str) -> str:
    """Build an obsidian://open URI for a POSIX relative vault path."""
    normalized = rel_path.replace("\\", "/").lstrip("/")
    if normalized.lower().endswith(".md"):
        normalized = normalized[:-3]
    return f"obsidian://open?vault={quote(vault_name, safe='')}&file={quote(normalized, safe='')}"


@dataclass(slots=True)
class SyncStats:
    scanned_files: int = 0
    added_files: int = 0
    updated_files: int = 0
    deleted_files: int = 0
    unchanged_files: int = 0
    reused_embeddings: int = 0
    embedded_chunks: int = 0
    pending_embeddings: int = 0
    total_notes: int = 0
    total_chunks: int = 0
    embedding_error: str | None = None


@dataclass(slots=True)
class ParsedLink:
    target_raw: str
    alias: str = ""
    heading: str = ""
    is_embed: bool = False


@dataclass(slots=True)
class NoteLinkInfo:
    path: str | None
    target_raw: str
    title: str
    heading: str = ""
    alias: str = ""
    created_at: str = ""
    modified_at: str = ""
    obsidian_uri: str = ""


@dataclass(slots=True)
class NoteLinksResult:
    path: str
    title: str
    created_at: str = ""
    modified_at: str = ""
    obsidian_uri: str = ""
    outgoing_links: list[NoteLinkInfo] = field(default_factory=list)
    backlinks: list[NoteLinkInfo] = field(default_factory=list)
    second_hop: list[NoteLinkInfo] = field(default_factory=list)


@dataclass(slots=True)
class SearchHit:
    path: str
    title: str
    heading: str
    tags: list[str]
    snippet: str
    score: float
    match_type: str  # "hybrid" | "lexical" | "semantic" | "recent"
    obsidian_uri: str
    created_at: str = ""
    modified_at: str = ""
    links_out_count: int = 0
    backlinks_count: int = 0
    linked_notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class SearchResult:
    hits: list[SearchHit]
    mode: str  # "hybrid" | "lexical" | "semantic" | "recent"
    total_notes: int
    embedded_chunks: int
    total_chunks: int
    warning: str | None = None


@dataclass(slots=True)
class NoteContent:
    path: str
    title: str
    tags: list[str]
    headings: list[str]
    content: str
    truncated: bool
    total_chars: int
    obsidian_uri: str
    created_at: str = ""
    modified_at: str = ""
    outgoing_links: list[NoteLinkInfo] = field(default_factory=list)
    backlinks: list[NoteLinkInfo] = field(default_factory=list)


@dataclass(slots=True)
class ChunkDraft:
    chunk_index: int
    heading: str
    content: str


@dataclass(slots=True)
class ParsedNote:
    title: str
    tags: list[str]
    aliases: list[str]
    headings: list[str]
    body: str
    has_frontmatter: bool
    frontmatter: dict[str, object] = field(default_factory=dict)


def _strip_diacritics(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _normalize_match_text(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", text.strip())
    return _strip_diacritics(collapsed).casefold()


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in items:
        item = raw.strip()
        if not item:
            continue
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _parse_frontmatter_list(value: object, *, strip_hash: bool = False) -> list[str]:
    if value is None:
        return []
    raw_items: list[str] = []
    if isinstance(value, (list, tuple, set)):
        for elem in value:
            if elem is None or isinstance(elem, (dict, list, tuple, set)):
                continue
            raw_items.append(str(elem))
    elif isinstance(value, str):
        parts = re.split(r"[,;\n]+", value)
        for part in parts:
            stripped = part.strip()
            if not stripped:
                continue
            if strip_hash and " " in stripped and stripped.startswith("#"):
                raw_items.extend(stripped.split())
            else:
                raw_items.append(stripped)
    elif not isinstance(value, dict):
        raw_items.append(str(value))

    cleaned: list[str] = []
    for item in raw_items:
        item = item.strip()
        if strip_hash:
            item = item.lstrip("#").strip()
        if item:
            cleaned.append(item)
    return cleaned


def _split_frontmatter(text: str) -> tuple[dict[str, object], str, bool]:
    normalized = text.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}, normalized, False

    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() in ("---", "..."):
            end_idx = idx
            break

    if end_idx is None:
        return {}, normalized, False

    yaml_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    try:
        loaded = yaml.safe_load(yaml_text)
    except Exception:
        loaded = None

    meta = loaded if isinstance(loaded, dict) else {}
    return meta, body, True


def _extract_inline_tags(body: str) -> list[str]:
    tags: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in body.split("\n"):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                continue
        if in_fence:
            continue

        cleaned_line = _INLINE_CODE_RE.sub(" ", line)
        for match in _INLINE_TAG_RE.finditer(cleaned_line):
            tag = match.group(1).strip("/")
            if tag and not tag.isdigit():
                tags.append(tag)
    return tags


def _extract_headings(body: str) -> list[tuple[int, str, int]]:
    """Return list of (level, text, line_index) for markdown headings outside fenced code blocks."""
    results: list[tuple[int, str, int]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for idx, line in enumerate(body.split("\n")):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                continue
        if in_fence:
            continue

        heading_match = _HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            text = heading_match.group(2).strip()
            if text:
                results.append((level, text, idx))
    return results


def _parse_date_value(value: object) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[[") and text.endswith("]]"):
            text = text[2:-2].strip()
        if not text:
            return None

        iso_match = _ISO_DATE_RE.match(text)
        if iso_match:
            year, month, day = (
                int(iso_match.group(1)),
                int(iso_match.group(2)),
                int(iso_match.group(3)),
            )
            try:
                return date(year, month, day).isoformat()
            except ValueError:
                return None

        dmy_match = _DMY_DATE_RE.match(text)
        if dmy_match:
            day, month, year = (
                int(dmy_match.group(1)),
                int(dmy_match.group(2)),
                int(dmy_match.group(3)),
            )
            try:
                return date(year, month, day).isoformat()
            except ValueError:
                return None
    return None


def extract_note_dates(
    frontmatter: Mapping[str, object] | None,
    stat_result: Any,
) -> tuple[str, str]:
    """Extract (created_at, modified_at) as ISO YYYY-MM-DD strings from frontmatter and stat."""
    meta_lower = (
        {str(k).strip().casefold(): v for k, v in frontmatter.items()}
        if isinstance(frontmatter, Mapping)
        else {}
    )

    created_at = ""
    for key in _CREATED_DATE_KEYS:
        parsed = _parse_date_value(meta_lower.get(key))
        if parsed:
            created_at = parsed
            break

    st_ctime = getattr(stat_result, "st_ctime", None) if stat_result is not None else None
    st_mtime = getattr(stat_result, "st_mtime", None) if stat_result is not None else None

    if not created_at:
        if st_ctime is not None and st_mtime is not None:
            created_ts = min(float(st_ctime), float(st_mtime))
            created_at = datetime.fromtimestamp(created_ts).strftime("%Y-%m-%d")
        elif st_ctime is not None:
            created_at = datetime.fromtimestamp(float(st_ctime)).strftime("%Y-%m-%d")
        elif st_mtime is not None:
            created_at = datetime.fromtimestamp(float(st_mtime)).strftime("%Y-%m-%d")

    modified_at = ""
    if st_mtime is not None:
        modified_at = datetime.fromtimestamp(float(st_mtime)).strftime("%Y-%m-%d")
    else:
        for key in _MODIFIED_DATE_KEYS:
            parsed = _parse_date_value(meta_lower.get(key))
            if parsed:
                modified_at = parsed
                break

    return created_at, modified_at


def _is_non_note_target(target_raw: str) -> bool:
    normalized = target_raw.replace("\\", "/").strip()
    if not normalized:
        return True
    suffix = PurePosixPath(normalized).suffix.casefold()
    return suffix in _NON_NOTE_EXTENSIONS


def _parse_wikilink_inner(inner: str, is_embed: bool) -> ParsedLink | None:
    if "|" in inner:
        target_part, alias_part = inner.split("|", 1)
        if target_part.endswith("\\"):
            target_part = target_part[:-1]
    else:
        target_part, alias_part = inner, ""

    if "#" in target_part:
        target_raw, heading = target_part.split("#", 1)
    else:
        target_raw, heading = target_part, ""

    target_raw = target_raw.strip()
    heading = heading.strip()
    alias = alias_part.strip()
    if not target_raw or _is_non_note_target(target_raw):
        return None
    return ParsedLink(
        target_raw=target_raw,
        alias=alias,
        heading=heading,
        is_embed=is_embed,
    )


def _parse_markdown_link(label: str, raw_href: str, is_embed: bool) -> ParsedLink | None:
    href = raw_href.strip()
    if not href:
        return None
    if href.startswith("<") and ">" in href:
        href = href[1 : href.index(">")].strip()
    else:
        title_match = re.match(r'^(.+?)\s+(?:"[^"]*"|\'[^\']*\')\s*$', href)
        if title_match:
            href = title_match.group(1).strip()

    if not href or href.startswith("#") or _URI_SCHEME_RE.match(href):
        return None

    if "#" in href:
        path_part, heading_part = href.split("#", 1)
    else:
        path_part, heading_part = href, ""

    target_raw = unquote(path_part).strip()
    heading = unquote(heading_part).strip()
    alias = label.strip()
    if not target_raw or _is_non_note_target(target_raw):
        return None
    return ParsedLink(
        target_raw=target_raw,
        alias=alias,
        heading=heading,
        is_embed=is_embed,
    )


def _iter_frontmatter_strings(value: object) -> list[str]:
    result: list[str] = []
    if isinstance(value, str):
        result.append(value)
    elif isinstance(value, Mapping):
        for elem in value.values():
            result.extend(_iter_frontmatter_strings(elem))
    elif isinstance(value, (list, tuple, set)):
        for elem in value:
            result.extend(_iter_frontmatter_strings(elem))
    return result


def extract_note_links(
    markdown_body: str,
    frontmatter: Mapping[str, object] | None = None,
) -> list[ParsedLink]:
    """Extract deduplicated wikilinks and internal markdown note links, ignoring code & attachments."""
    raw_links: list[ParsedLink] = []

    if frontmatter:
        for text in _iter_frontmatter_strings(frontmatter):
            for match in _WIKILINK_RE.finditer(text):
                parsed_link = _parse_wikilink_inner(match.group(2), bool(match.group(1)))
                if parsed_link is not None:
                    raw_links.append(parsed_link)

    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in markdown_body.split("\n"):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
                continue
        if in_fence:
            continue

        cleaned_line = _INLINE_CODE_SPAN_RE.sub(" ", line)
        cleaned_line = _INLINE_CODE_RE.sub(" ", cleaned_line)

        wiki_matches = list(_WIKILINK_RE.finditer(cleaned_line))
        wiki_spans = [(m.start(), m.end()) for m in wiki_matches]

        line_events: list[tuple[int, ParsedLink]] = []
        for match in wiki_matches:
            parsed_link = _parse_wikilink_inner(match.group(2), bool(match.group(1)))
            if parsed_link is not None:
                line_events.append((match.start(), parsed_link))

        for match in _MARKDOWN_LINK_RE.finditer(cleaned_line):
            m_start, m_end = match.start(), match.end()
            if any(w_start < m_end and m_start < w_end for w_start, w_end in wiki_spans):
                continue
            parsed_link = _parse_markdown_link(match.group(2), match.group(3), bool(match.group(1)))
            if parsed_link is not None:
                line_events.append((m_start, parsed_link))

        line_events.sort(key=lambda item: item[0])
        for _, parsed_link in line_events:
            raw_links.append(parsed_link)

    deduped: list[ParsedLink] = []
    seen: set[tuple[str, str, bool]] = set()
    for link in raw_links:
        key = (
            link.target_raw.replace("\\", "/").strip().casefold(),
            link.heading.strip().casefold(),
            link.is_embed,
        )
        if key not in seen:
            seen.add(key)
            deduped.append(link)
    return deduped


def _pick_closest_path(source_path: str, candidates: Sequence[str]) -> str:
    if len(candidates) == 1:
        return candidates[0]
    src_parts = PurePosixPath(source_path).parent.parts

    def _sort_key(cand: str) -> tuple[int, int, str]:
        cand_parts = PurePosixPath(cand).parent.parts
        common = 0
        for s_part, c_part in zip(src_parts, cand_parts):
            if s_part.casefold() == c_part.casefold():
                common += 1
            else:
                break
        distance = (len(src_parts) - common) + (len(cand_parts) - common)
        return (distance, len(cand_parts), cand.casefold())

    return min(candidates, key=_sort_key)


def _short_note_name(rel_path: str) -> str:
    return rel_path[:-3] if rel_path.casefold().endswith(".md") else rel_path


def parse_markdown_note(raw_text: str, fallback_title: str) -> ParsedNote:
    """Parse YAML frontmatter, inline tags, aliases, headings, and body from a markdown note."""
    meta, body, has_frontmatter = _split_frontmatter(raw_text)
    meta_lower = {str(k).strip().casefold(): v for k, v in meta.items()}

    headings_info = _extract_headings(body)
    headings = [text for _, text, _ in headings_info]

    raw_title = meta_lower.get("title")
    title = ""
    if raw_title is not None and not isinstance(raw_title, (dict, list, tuple, set)):
        title = str(raw_title).strip()
    if not title:
        for level, heading_text, _ in headings_info:
            if level == 1:
                title = heading_text
                break
    if not title:
        title = fallback_title

    fm_tags = _parse_frontmatter_list(meta_lower.get("tags"), strip_hash=True)
    fm_tags.extend(_parse_frontmatter_list(meta_lower.get("tag"), strip_hash=True))
    inline_tags = _extract_inline_tags(body)
    tags = _dedupe_preserve_order([*fm_tags, *inline_tags])

    fm_aliases = _parse_frontmatter_list(meta_lower.get("aliases"))
    fm_aliases.extend(_parse_frontmatter_list(meta_lower.get("alias")))
    aliases = _dedupe_preserve_order(fm_aliases)

    return ParsedNote(
        title=title,
        tags=tags,
        aliases=aliases,
        headings=headings,
        body=body,
        has_frontmatter=has_frontmatter,
        frontmatter=meta,
    )


def _split_paragraphs_preserving_fences(text: str) -> list[str]:
    paragraphs: list[str] = []
    current: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in text.split("\n"):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
            current.append(line)
            continue

        if not in_fence and not line.strip():
            if current:
                block = "\n".join(current).strip()
                if block:
                    paragraphs.append(block)
                current = []
        else:
            current.append(line)

    if current:
        block = "\n".join(current).strip()
        if block:
            paragraphs.append(block)
    return paragraphs


def _tail_overlap(text: str, overlap_chars: int) -> str:
    if overlap_chars <= 0 or not text:
        return ""
    if len(text) <= overlap_chars:
        return text
    snippet = text[-overlap_chars:]
    boundary = re.search(r"\s+", snippet)
    if boundary and boundary.end() < len(snippet):
        snippet = snippet[boundary.end() :]
    return snippet.strip()


def _split_oversized_block(block: str, max_chars: int, overlap_chars: int) -> list[str]:
    if len(block) <= max_chars:
        return [block]

    parts: list[str] = []
    n = len(block)
    start = 0
    safe_overlap = min(overlap_chars, max(0, max_chars // 3))

    while start < n:
        end = min(start + max_chars, n)
        if end < n:
            window = block[start:end]
            split_pos = -1
            for sep in ("\n", ". ", "! ", "? ", "; ", " "):
                pos = window.rfind(sep)
                if pos > max_chars // 2:
                    split_pos = pos + len(sep)
                    break
            if split_pos > 0:
                end = start + split_pos

        piece = block[start:end].strip()
        if piece:
            parts.append(piece)

        if end >= n:
            break
        next_start = max(start + 1, end - safe_overlap)
        if next_start < n and next_start > start:
            ws = block.find(" ", next_start, end)
            if ws != -1 and ws + 1 < end:
                next_start = ws + 1
        start = next_start

    return parts


def _chunk_section_text(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    paragraphs = _split_paragraphs_preserving_fences(cleaned)
    expanded: list[str] = []
    for para in paragraphs:
        if len(para) <= max_chars:
            expanded.append(para)
        else:
            expanded.extend(_split_oversized_block(para, max_chars, overlap_chars))

    chunks: list[str] = []
    current_parts: list[str] = []
    current_len = 0

    for para in expanded:
        sep_len = 2 if current_parts else 0
        if current_parts and current_len + sep_len + len(para) > max_chars:
            chunk_text = "\n\n".join(current_parts).strip()
            if chunk_text:
                chunks.append(chunk_text)

            overlap = _tail_overlap(chunk_text, overlap_chars)
            if overlap and len(overlap) + 2 + len(para) <= max_chars:
                current_parts = [overlap, para]
                current_len = len(overlap) + 2 + len(para)
            else:
                current_parts = [para]
                current_len = len(para)
        else:
            current_parts.append(para)
            current_len += sep_len + len(para)

    if current_parts:
        chunk_text = "\n\n".join(current_parts).strip()
        if chunk_text:
            chunks.append(chunk_text)

    return chunks


def chunk_markdown(
    body: str,
    max_chars: int = MAX_CHUNK_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
) -> list[ChunkDraft]:
    """Split markdown body into semantic chunks organized by #..#### heading breadcrumbs."""
    sections: list[tuple[str, list[str]]] = []
    stack: list[tuple[int, str]] = []
    current_heading = ""
    current_lines: list[str] = []

    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in body.split("\n"):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
            current_lines.append(line)
            continue

        if not in_fence:
            heading_match = _HEADING_RE.match(line)
            if heading_match:
                level = len(heading_match.group(1))
                heading_text = heading_match.group(2).strip()
                if level <= 4 and heading_text:
                    if any(item.strip() for item in current_lines):
                        sections.append((current_heading, current_lines))
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    stack.append((level, heading_text))
                    current_heading = " > ".join(item[1] for item in stack)
                    current_lines = [line]
                    continue

        current_lines.append(line)

    if any(item.strip() for item in current_lines):
        sections.append((current_heading, current_lines))

    drafts: list[ChunkDraft] = []
    chunk_index = 0
    for heading, lines in sections:
        section_text = "\n".join(lines).strip()
        for piece in _chunk_section_text(section_text, max_chars=max_chars, overlap_chars=overlap_chars):
            drafts.append(ChunkDraft(chunk_index=chunk_index, heading=heading, content=piece))
            chunk_index += 1
    return drafts


def _format_embedding_input(title: str, heading: str, tags: Sequence[str], content: str) -> str:
    header_parts: list[str] = []
    if title:
        header_parts.append(f"Title: {title}")
    if heading:
        header_parts.append(f"Section: {heading}")
    if tags:
        header_parts.append(f"Tags: {', '.join(tags)}")
    prefix = "\n".join(header_parts)
    if prefix and content:
        combined = f"{prefix}\n\n{content}"
    else:
        combined = prefix or content
    return combined[:MAX_EMBED_INPUT_CHARS]


def _chunk_content_hash(title: str, heading: str, tags: Sequence[str], content: str) -> str:
    embed_text = _format_embedding_input(title, heading, tags, content)
    return hashlib.sha256(embed_text.encode("utf-8")).hexdigest()


def _parse_json_list(raw: str) -> list[str]:
    if not raw:
        return []
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, list):
            return [str(item) for item in loaded if str(item).strip()]
    except Exception:
        pass
    return [part for part in raw.split() if part]


def _normalize_folder_filter(folder: str | None) -> str | None:
    if not folder:
        return None
    cleaned = folder.replace("\\", "/").strip().strip("/")
    return cleaned.casefold() if cleaned else None


def _normalize_tag_filter(tag: str | None) -> str | None:
    if not tag:
        return None
    cleaned = tag.strip().lstrip("#").strip()
    return cleaned.casefold() if cleaned else None


def _matches_folder(rel_path: str, folder_norm: str | None) -> bool:
    if not folder_norm:
        return True
    lower = rel_path.casefold()
    return lower == folder_norm or lower.startswith(folder_norm + "/")


def _matches_tag(tags: Sequence[str], tag_norm: str | None) -> bool:
    if not tag_norm:
        return True
    for item in tags:
        lower = item.casefold()
        if lower == tag_norm or lower.startswith(tag_norm + "/"):
            return True
    return False


def _normalize_date_filter(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    parsed = _parse_date_value(cleaned)
    if parsed is None:
        raise ValueError(f"Invalid date filter (expected YYYY-MM-DD): {raw}")
    return parsed


def _matches_date_filters(
    created_at: str,
    modified_at: str,
    *,
    modified_after: str | None = None,
    modified_before: str | None = None,
    created_after: str | None = None,
    created_before: str | None = None,
) -> bool:
    if modified_after and (not modified_at or modified_at < modified_after):
        return False
    if modified_before and (not modified_at or modified_at > modified_before):
        return False
    if created_after and (not created_at or created_at < created_after):
        return False
    if created_before and (not created_at or created_at > created_before):
        return False
    return True


def _extract_query_tokens(query: str) -> list[str]:
    tokens = _TOKEN_RE.findall(query)
    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        cleaned = token.strip()
        if not cleaned:
            continue
        key = _strip_diacritics(cleaned).casefold()
        if key not in seen:
            seen.add(key)
            result.append(cleaned)
        if len(result) >= 24:
            break
    return result


def _build_fts_query(tokens: Sequence[str], operator: str) -> str:
    terms: list[str] = []
    for token in tokens:
        escaped = token.replace('"', '""')
        if len(token) >= 4:
            terms.append(f'"{escaped}"*')
        else:
            terms.append(f'"{escaped}"')
    return f" {operator} ".join(terms)


def _make_snippet(content: str, query_tokens: Sequence[str], max_chars: int = MAX_SNIPPET_CHARS) -> str:
    cleaned = re.sub(r"[ \t]+", " ", content)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned

    folded_content = _strip_diacritics(cleaned).casefold()
    match_pos = -1
    for token in query_tokens:
        folded_token = _strip_diacritics(token).casefold()
        if len(folded_token) < 2:
            continue
        idx = folded_content.find(folded_token)
        if idx != -1 and (match_pos == -1 or idx < match_pos):
            match_pos = idx

    if match_pos == -1 or match_pos < max_chars // 3:
        start = 0
    else:
        start = max(0, match_pos - max_chars // 4)
        ws = cleaned.find(" ", start, match_pos)
        if ws != -1 and ws + 1 < match_pos:
            start = ws + 1

    prefix = "..." if start > 0 else ""
    budget = max_chars - len(prefix)
    end = start + budget
    if end < len(cleaned):
        budget_with_suffix = max(1, budget - 3)
        raw_end = start + budget_with_suffix
        ws = cleaned.rfind(" ", start + budget_with_suffix // 2, raw_end)
        if ws != -1:
            raw_end = ws
        excerpt = cleaned[start:raw_end].rstrip()
        return f"{prefix}{excerpt}..."

    return f"{prefix}{cleaned[start:].strip()}"


def _extract_section_by_heading(body: str, target_heading: str) -> str | None:
    target_norm = _normalize_match_text(target_heading)
    if not target_norm:
        return None

    lines = body.split("\n")
    stack: list[tuple[int, str]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    start_line: int | None = None
    start_level: int | None = None
    end_line = len(lines)

    for idx, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                in_fence = False
            continue
        if in_fence:
            continue

        heading_match = _HEADING_RE.match(line)
        if not heading_match:
            continue

        level = len(heading_match.group(1))
        text = heading_match.group(2).strip()

        if start_line is not None and start_level is not None:
            if level <= start_level:
                end_line = idx
                break
            continue

        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, text))
        breadcrumb = " > ".join(item[1] for item in stack)

        if _normalize_match_text(text) == target_norm or _normalize_match_text(breadcrumb) == target_norm:
            start_line = idx
            start_level = level

    if start_line is None:
        return None
    return "\n".join(lines[start_line:end_line]).strip()


class ObsidianVaultRAG:
    """SQLite FTS5 + NumPy hybrid retrieval engine for an Obsidian vault."""

    speciality_privacy_version = POLICY_VERSION

    def __init__(
        self,
        vault_path: str | Path,
        db_path: Path | None = None,
        *,
        secrets: SecretStore | None = None,
        embedding_model: str = DEFAULT_EMBEDDING_MODEL,
        embed_fn: EmbedFn | None = None,
        api_key: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        self.vault_path = Path(vault_path)
        self.db_path = Path(db_path) if db_path is not None else default_vault_rag_db_path()
        self.embedding_model = embedding_model
        self._secrets = secrets
        self._embed_fn = embed_fn
        self._explicit_api_key = api_key
        self._timeout_seconds = timeout_seconds

        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_db()

        self._db_version = 1
        self._cached_version = -1
        self._cached_chunk_ids: list[int] = []
        self._cached_paths: list[str] = []
        self._cached_tags: list[list[str]] = []
        self._cached_created_at: list[str] = []
        self._cached_modified_at: list[str] = []
        self._cached_matrix: np.ndarray | None = None

    def __enter__(self) -> ObsidianVaultRAG:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_db(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            with self._conn:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS meta ("
                    "key TEXT PRIMARY KEY, "
                    "value TEXT NOT NULL)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS files ("
                    "path TEXT PRIMARY KEY, "
                    "mtime_ns INTEGER NOT NULL, "
                    "size INTEGER NOT NULL, "
                    "sha256 TEXT NOT NULL, "
                    "title TEXT NOT NULL, "
                    "tags TEXT NOT NULL, "
                    "aliases TEXT NOT NULL, "
                    "headings TEXT NOT NULL, "
                    "updated_at REAL NOT NULL, "
                    "created_at TEXT NOT NULL DEFAULT '', "
                    "modified_at TEXT NOT NULL DEFAULT '')"
                )
                file_cols = {
                    str(row["name"])
                    for row in self._conn.execute("PRAGMA table_info(files)").fetchall()
                }
                if "created_at" not in file_cols:
                    self._conn.execute(
                        "ALTER TABLE files ADD COLUMN created_at TEXT NOT NULL DEFAULT ''"
                    )
                if "modified_at" not in file_cols:
                    self._conn.execute(
                        "ALTER TABLE files ADD COLUMN modified_at TEXT NOT NULL DEFAULT ''"
                    )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_files_modified_at ON files(modified_at)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_files_created_at ON files(created_at)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_files_mtime_ns ON files(mtime_ns)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS chunks ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "path TEXT NOT NULL, "
                    "chunk_index INTEGER NOT NULL, "
                    "heading TEXT NOT NULL, "
                    "content TEXT NOT NULL, "
                    "content_hash TEXT NOT NULL, "
                    "embedding BLOB, "
                    "embedding_model TEXT, "
                    "embedding_dim INTEGER, "
                    "FOREIGN KEY(path) REFERENCES files(path) ON DELETE CASCADE)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_chunks_content_hash ON chunks(content_hash)"
                )
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS note_links ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "source_path TEXT NOT NULL, "
                    "target_raw TEXT NOT NULL, "
                    "target_path TEXT, "
                    "alias TEXT NOT NULL DEFAULT '', "
                    "heading TEXT NOT NULL DEFAULT '', "
                    "is_embed INTEGER NOT NULL DEFAULT 0, "
                    "FOREIGN KEY(source_path) REFERENCES files(path) ON DELETE CASCADE)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_note_links_source ON note_links(source_path)"
                )
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_note_links_target ON note_links(target_path)"
                )
                self._conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5("
                    "path, title, tags, aliases, heading, content, "
                    "tokenize='unicode61 remove_diacritics 2')"
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    ("schema_version", SCHEMA_VERSION),
                )
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    ("vault_path", str(self.vault_path)),
                )

    def _resolve_openai_api_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip()
        if self._secrets is not None:
            try:
                return (self._secrets.get_secret("OPENAI_API_KEY") or "").strip()
            except Exception:
                return ""
        try:
            return (SecretStore().get_secret("OPENAI_API_KEY") or "").strip()
        except Exception:
            return ""

    def _can_embed(self) -> bool:
        return self._embed_fn is not None or bool(self._resolve_openai_api_key())

    def _embed_texts(self, texts: list[str]) -> list[np.ndarray]:
        if not texts:
            return []

        if self._embed_fn is not None:
            raw_vectors = list(self._embed_fn(texts))
        else:
            api_key = self._resolve_openai_api_key()
            if not api_key:
                raise RuntimeError("OPENAI_API_KEY not configured")
            with httpx.Client(timeout=self._timeout_seconds) as client:
                response = client.post(
                    OPENAI_EMBEDDINGS_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={"model": self.embedding_model, "input": texts},
                )
                response.raise_for_status()
                payload = response.json()
            data = payload.get("data")
            if not isinstance(data, list):
                raise ValueError("Unexpected OpenAI embeddings response format")
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
            raw_vectors = [item["embedding"] for item in ordered]

        if len(raw_vectors) != len(texts):
            raise ValueError(
                f"Embedding count mismatch: expected {len(texts)}, got {len(raw_vectors)}"
            )

        normalized: list[np.ndarray] = []
        for raw_vec in raw_vectors:
            arr = np.asarray(raw_vec, dtype=np.float32).reshape(-1)
            if arr.size == 0:
                raise ValueError("Empty embedding vector returned")
            norm = float(np.linalg.norm(arr))
            if norm > 0.0:
                arr = arr / norm
            normalized.append(arr.astype(np.float32, copy=False))
        return normalized

    def _iter_vault_markdown_files(self) -> dict[str, tuple[Path, os.stat_result]]:
        """Walk the vault and return {posix_rel_path: (abs_path, stat_result)}."""
        discovered: dict[str, tuple[Path, os.stat_result]] = {}
        vault_root = self.vault_path
        if not vault_root.is_dir():
            return discovered

        for dirpath, dirnames, filenames in os.walk(vault_root):
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".") and d.casefold() not in _IGNORED_DIR_NAMES
            ]
            base = Path(dirpath)
            for filename in filenames:
                lower = filename.casefold()
                if filename.startswith(".") or not lower.endswith(".md") or lower.endswith(".chat.md"):
                    continue
                full_path = base / filename
                try:
                    relative = full_path.relative_to(vault_root).as_posix()
                    if not allowed_source(vault_root, relative):
                        continue
                    st = full_path.stat()
                except OSError:
                    continue
                rel_path = full_path.relative_to(vault_root).as_posix()
                discovered[rel_path] = (full_path, st)

        return discovered

    def speciality_privacy_barrier(self):
        """Discard ineligible rows, including stale indexes from before the policy."""
        targets = generated_link_targets(self.vault_path)
        target_revision = hashlib.sha256(json.dumps(sorted(targets), ensure_ascii=False).encode()).hexdigest()
        with self._lock, self._conn:
            self._speciality_targets = targets
            data_version = self._conn.execute('PRAGMA data_version').fetchone()[0]
            paths = {str(row[0]): str(row[1]) for row in self._conn.execute('SELECT path,sha256 FROM files')}
            policy = self._conn.execute("SELECT value FROM meta WHERE key='speciality_privacy_version'").fetchone()
            legacy = not policy or policy[0] != POLICY_VERSION
            previous_targets = self._conn.execute(
                "SELECT value FROM meta WHERE key='speciality_link_targets'").fetchone()
            links_changed = not previous_targets or previous_targets[0] != target_revision
            blocked = {
                path for path in paths if reserved_path(path) or
                ((self.vault_path / path).exists() and not allowed_source(self.vault_path, path))
            }
            if legacy or links_changed:
                for path in paths.keys() - blocked:
                    try:
                        raw = (self.vault_path / path).read_bytes()
                        text = raw.decode('utf-8', errors='replace')
                        if (legacy and hashlib.sha256(raw).hexdigest() != paths[path]) or self._safe_links(text, path) != text:
                            blocked.add(path)
                    except OSError:
                        blocked.add(path)
            for path in blocked:
                self._delete_file_rows_locked(path)
            for row in self._conn.execute('SELECT id,target_raw,target_path,source_path FROM note_links').fetchall():
                if (row[2] in blocked or self._private_link(row[1], row[3])
                        or (row[2] and self._private_link(row[2], row[3]))):
                    self._conn.execute('DELETE FROM note_links WHERE id=?', (row[0],))
            if blocked or data_version != getattr(self, '_speciality_data_version', None):
                self._db_version += 1
            self._speciality_data_version = data_version
            self._conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)',
                               ('speciality_privacy_version', POLICY_VERSION))
            self._conn.execute('INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)',
                               ('speciality_link_targets', target_revision))

    def _private_link(self, target, origin):
        return restricted_link(target, getattr(self, '_speciality_targets', ()), origin)

    def _safe_links(self, text, origin):
        return without_generated_links(text, getattr(self, '_speciality_targets', ()), origin)

    def _delete_file_rows_locked(self, rel_path: str) -> None:
        self._conn.execute(
            "DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE path = ?)",
            (rel_path,),
        )
        self._conn.execute("DELETE FROM chunks WHERE path = ?", (rel_path,))
        self._conn.execute("DELETE FROM note_links WHERE source_path = ?", (rel_path,))
        self._conn.execute("DELETE FROM files WHERE path = ?", (rel_path,))

    def _replace_note_links_locked(self, rel_path: str, links: Sequence[ParsedLink]) -> None:
        self._conn.execute("DELETE FROM note_links WHERE source_path = ?", (rel_path,))
        if not links:
            return
        self._conn.executemany(
            "INSERT INTO note_links(source_path, target_raw, target_path, alias, heading, is_embed) "
            "VALUES (?, ?, NULL, ?, ?, ?)",
            [
                (
                    rel_path,
                    link.target_raw,
                    link.alias,
                    link.heading,
                    1 if link.is_embed else 0,
                )
                for link in links if not self._private_link(link.target_raw, rel_path)
            ],
        )

    def _build_link_resolution_index_locked(
        self,
    ) -> tuple[
        dict[str, str],
        dict[str, str],
        dict[str, list[str]],
        dict[str, list[str]],
        dict[str, list[str]],
        list[tuple[str, str]],
    ]:
        rows = self._conn.execute("SELECT path, title, aliases FROM files").fetchall()
        by_rel_path: dict[str, str] = {}
        by_rel_no_ext: dict[str, str] = {}
        by_stem: dict[str, list[str]] = {}
        by_title: dict[str, list[str]] = {}
        by_alias: dict[str, list[str]] = {}
        all_rel_no_ext: list[tuple[str, str]] = []

        for row in rows:
            rel_path = str(row["path"])
            rel_no_ext = _short_note_name(rel_path)
            by_rel_path[rel_path.casefold()] = rel_path
            rel_no_ext_lower = rel_no_ext.casefold()
            by_rel_no_ext[rel_no_ext_lower] = rel_path
            all_rel_no_ext.append((rel_no_ext_lower, rel_path))

            stem_key = PurePosixPath(rel_path).stem.casefold()
            if stem_key:
                by_stem.setdefault(stem_key, []).append(rel_path)

            title_key = str(row["title"]).strip().casefold()
            if title_key:
                by_title.setdefault(title_key, []).append(rel_path)

            for alias in _parse_json_list(str(row["aliases"])):
                alias_key = alias.strip().casefold()
                if alias_key:
                    by_alias.setdefault(alias_key, []).append(rel_path)

        return by_rel_path, by_rel_no_ext, by_stem, by_title, by_alias, all_rel_no_ext

    @staticmethod
    def _resolve_single_link(
        source_path: str,
        target_raw: str,
        index: tuple[
            dict[str, str],
            dict[str, str],
            dict[str, list[str]],
            dict[str, list[str]],
            dict[str, list[str]],
            list[tuple[str, str]],
        ],
    ) -> str | None:
        by_rel_path, by_rel_no_ext, by_stem, by_title, by_alias, all_rel_no_ext = index
        raw = target_raw.replace("\\", "/").strip()
        if not raw:
            return None

        # 1. Exact relative path from vault root (foo/bar.md or foo/bar + .md)
        clean = raw.lstrip("/")
        clean_lower = clean.casefold()
        if clean_lower in by_rel_path:
            return by_rel_path[clean_lower]
        clean_no_ext_lower = _short_note_name(clean).casefold()
        if clean_no_ext_lower in by_rel_no_ext:
            return by_rel_no_ext[clean_no_ext_lower]

        # 2. Path relative to the source note's folder (e.g. ./outra.md, ../Outra.md)
        source_dir = posixpath.dirname(source_path)
        joined = posixpath.join(source_dir, raw) if source_dir else raw
        rel_resolved = posixpath.normpath(joined)
        if rel_resolved != "." and rel_resolved != ".." and not rel_resolved.startswith("../"):
            rel_resolved_clean = rel_resolved.lstrip("/")
            rel_resolved_lower = rel_resolved_clean.casefold()
            if rel_resolved_lower in by_rel_path:
                return by_rel_path[rel_resolved_lower]
            rel_resolved_no_ext_lower = _short_note_name(rel_resolved_clean).casefold()
            if rel_resolved_no_ext_lower in by_rel_no_ext:
                return by_rel_no_ext[rel_resolved_no_ext_lower]

        # Explicit relative markdown paths (./ or ../) do not fall back to global stem/title.
        if raw.startswith("./") or raw.startswith("../"):
            return None

        # 2b. Obsidian shortest-path folder suffix (e.g. [[Sub/Nota]] -> Projects/Sub/Nota.md)
        if "/" in clean_no_ext_lower:
            suffix = "/" + clean_no_ext_lower
            suffix_matches = [
                rel_path
                for rel_no_ext_l, rel_path in all_rel_no_ext
                if rel_no_ext_l.endswith(suffix)
            ]
            if suffix_matches:
                return _pick_closest_path(source_path, suffix_matches)
        else:
            # 3. Stem match (prefer same folder or closest path)
            stem_matches = by_stem.get(clean_no_ext_lower)
            if stem_matches:
                return _pick_closest_path(source_path, stem_matches)

        # 4. Title or aliases match (case-insensitive)
        title_matches = by_title.get(clean_no_ext_lower)
        if title_matches:
            return _pick_closest_path(source_path, title_matches)

        alias_matches = by_alias.get(clean_no_ext_lower)
        if alias_matches:
            return _pick_closest_path(source_path, alias_matches)

        return None

    def _resolve_all_note_links_locked(self) -> None:
        index = self._build_link_resolution_index_locked()
        rows = self._conn.execute(
            "SELECT id, source_path, target_raw, target_path FROM note_links"
        ).fetchall()
        updates: list[tuple[str | None, int]] = []
        for row in rows:
            resolved = self._resolve_single_link(
                str(row["source_path"]),
                str(row["target_raw"]),
                index,
            )
            current = row["target_path"]
            if resolved != current:
                updates.append((resolved, int(row["id"])))
        if updates:
            self._conn.executemany(
                "UPDATE note_links SET target_path = ? WHERE id = ?",
                updates,
            )

    def _db_counts_locked(self) -> tuple[int, int, int]:
        total_notes = int(self._conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        total_chunks = int(self._conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        embedded_chunks = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL AND embedding_model = ?",
                (self.embedding_model,),
            ).fetchone()[0]
        )
        return total_notes, total_chunks, embedded_chunks

    def sync_index(
        self,
        embed: bool = True,
        max_embed_batches: int | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> SyncStats:
        """Incrementally sync markdown files (Phase 1) and generate missing embeddings (Phase 2)."""
        self.speciality_privacy_barrier()
        stats = SyncStats()
        if on_progress:
            on_progress("Escaneando vault do Obsidian...")

        scanned = self._iter_vault_markdown_files()
        stats.scanned_files = len(scanned)
        now = time.time()

        with self._lock:
            meta_row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'metadata_schema_version'"
            ).fetchone()
            needs_metadata_backfill = (
                meta_row is None or str(meta_row["value"]) != METADATA_SCHEMA_VERSION
            )

            existing = {
                str(row["path"]): (
                    int(row["mtime_ns"]),
                    int(row["size"]),
                    str(row["sha256"]),
                    str(row["created_at"] or ""),
                    str(row["modified_at"] or ""),
                )
                for row in self._conn.execute(
                    "SELECT path, mtime_ns, size, sha256, created_at, modified_at FROM files"
                ).fetchall()
            }

            deleted_paths = [p for p in existing if p not in scanned]
            links_changed = bool(deleted_paths)
            metadata_changed = False

            with self._conn:
                for rel_path in deleted_paths:
                    self._delete_file_rows_locked(rel_path)
                    stats.deleted_files += 1

                for rel_path, (full_path, st) in scanned.items():
                    mtime_ns = st.st_mtime_ns
                    size = st.st_size
                    prev = existing.get(rel_path)
                    if prev is not None and prev[0] == mtime_ns and prev[1] == size:
                        if needs_metadata_backfill or not prev[3] or not prev[4]:
                            try:
                                raw_bytes = full_path.read_bytes()
                            except OSError:
                                stats.unchanged_files += 1
                                continue
                            text = self._safe_links(raw_bytes.decode("utf-8", errors="replace"), rel_path)
                            if generated(rel_path, text):
                                self._delete_file_rows_locked(rel_path)
                                stats.deleted_files += 1
                                continue
                            fm, body, _ = _split_frontmatter(text)
                            created_at, modified_at = extract_note_dates(fm, st)
                            links = extract_note_links(body, frontmatter=fm)
                            self._conn.execute(
                                "UPDATE files SET created_at = ?, modified_at = ? WHERE path = ?",
                                (created_at, modified_at, rel_path),
                            )
                            self._replace_note_links_locked(rel_path, links)
                            links_changed = True
                            metadata_changed = True
                        stats.unchanged_files += 1
                        continue

                    try:
                        raw_bytes = full_path.read_bytes()
                    except OSError:
                        continue

                    if generated(rel_path, raw_bytes.decode('utf-8', errors='replace')):
                        self._delete_file_rows_locked(rel_path)
                        stats.deleted_files += 1
                        links_changed = True
                        continue
                    sha256 = hashlib.sha256(raw_bytes).hexdigest()
                    if prev is not None and prev[2] == sha256:
                        text = self._safe_links(raw_bytes.decode("utf-8", errors="replace"), rel_path)
                        fm, body, _ = _split_frontmatter(text)
                        created_at, modified_at = extract_note_dates(fm, st)
                        self._conn.execute(
                            "UPDATE files SET mtime_ns = ?, size = ?, created_at = ?, modified_at = ?, "
                            "updated_at = ? WHERE path = ?",
                            (mtime_ns, size, created_at, modified_at, now, rel_path),
                        )
                        metadata_changed = True
                        if needs_metadata_backfill or not prev[3] or not prev[4]:
                            links = extract_note_links(body, frontmatter=fm)
                            self._replace_note_links_locked(rel_path, links)
                            links_changed = True
                        stats.unchanged_files += 1
                        continue

                    text = self._safe_links(raw_bytes.decode("utf-8", errors="replace"), rel_path)
                    parsed = parse_markdown_note(text, fallback_title=full_path.stem)
                    created_at, modified_at = extract_note_dates(parsed.frontmatter, st)
                    links = extract_note_links(parsed.body, frontmatter=parsed.frontmatter)
                    drafts = chunk_markdown(parsed.body)
                    if not drafts and parsed.has_frontmatter and (parsed.title or parsed.tags or parsed.aliases):
                        drafts = [ChunkDraft(chunk_index=0, heading="", content="")]

                    old_embeddings: dict[str, tuple[bytes, str, int]] = {}
                    if prev is not None:
                        for row in self._conn.execute(
                            "SELECT content_hash, embedding, embedding_model, embedding_dim "
                            "FROM chunks WHERE path = ? AND embedding IS NOT NULL AND embedding_model = ?",
                            (rel_path, self.embedding_model),
                        ).fetchall():
                            old_embeddings[str(row["content_hash"])] = (
                                bytes(row["embedding"]),
                                str(row["embedding_model"]),
                                int(row["embedding_dim"]),
                            )

                    self._conn.execute(
                        "DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE path = ?)",
                        (rel_path,),
                    )
                    self._conn.execute("DELETE FROM chunks WHERE path = ?", (rel_path,))

                    self._conn.execute(
                        "INSERT INTO files("
                        "path, mtime_ns, size, sha256, title, tags, aliases, headings, "
                        "updated_at, created_at, modified_at"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(path) DO UPDATE SET "
                        "mtime_ns = excluded.mtime_ns, "
                        "size = excluded.size, "
                        "sha256 = excluded.sha256, "
                        "title = excluded.title, "
                        "tags = excluded.tags, "
                        "aliases = excluded.aliases, "
                        "headings = excluded.headings, "
                        "updated_at = excluded.updated_at, "
                        "created_at = excluded.created_at, "
                        "modified_at = excluded.modified_at",
                        (
                            rel_path,
                            mtime_ns,
                            size,
                            sha256,
                            parsed.title,
                            json.dumps(parsed.tags, ensure_ascii=False),
                            json.dumps(parsed.aliases, ensure_ascii=False),
                            json.dumps(parsed.headings, ensure_ascii=False),
                            now,
                            created_at,
                            modified_at,
                        ),
                    )
                    self._replace_note_links_locked(rel_path, links)
                    links_changed = True

                    tags_fts = " ".join(parsed.tags)
                    aliases_fts = " ".join(parsed.aliases)

                    for draft in drafts:
                        content_hash = _chunk_content_hash(
                            parsed.title, draft.heading, parsed.tags, draft.content
                        )
                        reused = old_embeddings.get(content_hash)
                        if reused is not None:
                            emb_blob, emb_model, emb_dim = reused
                            stats.reused_embeddings += 1
                        else:
                            emb_blob, emb_model, emb_dim = None, None, None

                        cursor = self._conn.execute(
                            "INSERT INTO chunks("
                            "path, chunk_index, heading, content, content_hash, "
                            "embedding, embedding_model, embedding_dim"
                            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                rel_path,
                                draft.chunk_index,
                                draft.heading,
                                draft.content,
                                content_hash,
                                emb_blob,
                                emb_model,
                                emb_dim,
                            ),
                        )
                        chunk_id = int(cursor.lastrowid)
                        self._conn.execute(
                            "INSERT INTO chunks_fts(rowid, path, title, tags, aliases, heading, content) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (
                                chunk_id,
                                rel_path,
                                parsed.title,
                                tags_fts,
                                aliases_fts,
                                draft.heading,
                                draft.content,
                            ),
                        )

                    if prev is None:
                        stats.added_files += 1
                    else:
                        stats.updated_files += 1

                if (
                    links_changed
                    or stats.added_files > 0
                    or stats.updated_files > 0
                    or stats.deleted_files > 0
                    or needs_metadata_backfill
                ):
                    self._resolve_all_note_links_locked()
                    self._conn.execute(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                        ("metadata_schema_version", METADATA_SCHEMA_VERSION),
                    )

            if (
                stats.added_files > 0
                or stats.updated_files > 0
                or stats.deleted_files > 0
                or metadata_changed
            ):
                self._db_version += 1

        # Phase 2: Generate embeddings in batches without holding the DB lock across HTTP calls.
        if embed and self._can_embed():
            batches_done = 0
            while max_embed_batches is None or batches_done < max_embed_batches:
                with self._lock:
                    rows = self._conn.execute(
                        "SELECT c.id, c.content_hash, c.heading, c.content, f.title, f.tags, c.path "
                        "FROM chunks c "
                        "JOIN files f ON f.path = c.path "
                        "WHERE c.embedding IS NULL OR c.embedding_model != ? "
                        "ORDER BY c.id LIMIT ?",
                        (self.embedding_model, EMBED_BATCH_SIZE),
                    ).fetchall()
                if not rows:
                    break

                if on_progress:
                    on_progress(f"Gerando embeddings (lote {batches_done + 1}, {len(rows)} trechos)...")

                rows = [row for row in rows if allowed_source(self.vault_path, str(row["path"]))]
                if not rows:
                    self.speciality_privacy_barrier()
                    continue
                texts = [
                    _format_embedding_input(
                        str(row["title"]),
                        str(row["heading"]),
                        _parse_json_list(str(row["tags"])),
                        self._safe_links(str(row["content"]), str(row["path"])),
                    )
                    for row in rows
                ]

                try:
                    vectors = self._embed_texts(texts)
                except Exception as exc:
                    stats.embedding_error = f"{type(exc).__name__}: {exc}"
                    break

                with self._lock:
                    with self._conn:
                        for row, vec in zip(rows, vectors):
                            self._conn.execute(
                                "UPDATE chunks SET embedding = ?, embedding_model = ?, embedding_dim = ? "
                                "WHERE id = ? AND content_hash = ?",
                                (
                                    vec.tobytes(),
                                    self.embedding_model,
                                    int(vec.shape[0]),
                                    int(row["id"]),
                                    str(row["content_hash"]),
                                ),
                            )
                    self._db_version += 1

                stats.embedded_chunks += len(rows)
                batches_done += 1

        with self._lock:
            total_notes, total_chunks, embedded_chunks = self._db_counts_locked()
            stats.total_notes = total_notes
            stats.total_chunks = total_chunks
            stats.pending_embeddings = max(0, total_chunks - embedded_chunks)

        return stats

    def _ensure_embedding_cache_locked(
        self,
    ) -> tuple[list[int], list[str], list[list[str]], list[str], list[str], np.ndarray | None]:
        if self._cached_version == self._db_version:
            return (
                self._cached_chunk_ids,
                self._cached_paths,
                self._cached_tags,
                self._cached_created_at,
                self._cached_modified_at,
                self._cached_matrix,
            )

        rows = self._conn.execute(
            "SELECT c.id, c.path, c.embedding, c.embedding_dim, f.tags, f.created_at, f.modified_at "
            "FROM chunks c "
            "JOIN files f ON f.path = c.path "
            "WHERE c.embedding IS NOT NULL AND c.embedding_model = ? AND c.embedding_dim IS NOT NULL "
            "ORDER BY c.id",
            (self.embedding_model,),
        ).fetchall()

        chunk_ids: list[int] = []
        paths: list[str] = []
        tags_list: list[list[str]] = []
        created_list: list[str] = []
        modified_list: list[str] = []
        vectors: list[np.ndarray] = []
        expected_dim: int | None = None

        for row in rows:
            dim = int(row["embedding_dim"])
            if dim <= 0:
                continue
            blob = bytes(row["embedding"])
            if len(blob) != dim * 4:
                continue
            if expected_dim is None:
                expected_dim = dim
            elif dim != expected_dim:
                continue
            vec = np.frombuffer(blob, dtype=np.float32)
            chunk_ids.append(int(row["id"]))
            paths.append(str(row["path"]))
            tags_list.append(_parse_json_list(str(row["tags"])))
            created_list.append(str(row["created_at"] or ""))
            modified_list.append(str(row["modified_at"] or ""))
            vectors.append(vec)

        matrix = np.vstack(vectors).astype(np.float32, copy=False) if vectors else None

        self._cached_version = self._db_version
        self._cached_chunk_ids = chunk_ids
        self._cached_paths = paths
        self._cached_tags = tags_list
        self._cached_created_at = created_list
        self._cached_modified_at = modified_list
        self._cached_matrix = matrix
        return chunk_ids, paths, tags_list, created_list, modified_list, matrix

    def _lexical_search_locked(
        self,
        tokens: Sequence[str],
        folder_norm: str | None,
        tag_norm: str | None,
        *,
        modified_after: str | None = None,
        modified_before: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        pool_size: int = RRF_CANDIDATE_POOL,
    ) -> list[int]:
        if not tokens:
            return []

        has_date_filter = bool(modified_after or modified_before or created_after or created_before)
        fetch_limit = max(pool_size * 4, 120) if (folder_norm or tag_norm or has_date_filter) else pool_size

        where_clauses = ["chunks_fts MATCH ?"]
        date_params: list[str] = []
        if modified_after:
            where_clauses.append("f.modified_at >= ?")
            date_params.append(modified_after)
        if modified_before:
            where_clauses.append("f.modified_at != '' AND f.modified_at <= ?")
            date_params.append(modified_before)
        if created_after:
            where_clauses.append("f.created_at >= ?")
            date_params.append(created_after)
        if created_before:
            where_clauses.append("f.created_at != '' AND f.created_at <= ?")
            date_params.append(created_before)
        where_sql = " AND ".join(where_clauses)

        def _run_fts(fts_expr: str) -> list[int]:
            try:
                rows = self._conn.execute(
                    f"SELECT c.id, c.path, f.tags "
                    f"FROM chunks_fts "
                    f"JOIN chunks c ON c.id = chunks_fts.rowid "
                    f"JOIN files f ON f.path = c.path "
                    f"WHERE {where_sql} "
                    f"ORDER BY bm25(chunks_fts, 0.5, 4.0, 2.5, 2.5, 2.0, 1.0) ASC "
                    f"LIMIT ?",
                    (fts_expr, *date_params, fetch_limit),
                ).fetchall()
            except sqlite3.OperationalError:
                return []

            matched: list[int] = []
            for row in rows:
                rel_path = str(row["path"])
                if not _matches_folder(rel_path, folder_norm):
                    continue
                tags = _parse_json_list(str(row["tags"]))
                if not _matches_tag(tags, tag_norm):
                    continue
                matched.append(int(row["id"]))
                if len(matched) >= pool_size:
                    break
            return matched

        if len(tokens) == 1:
            return _run_fts(_build_fts_query(tokens, "AND"))

        and_ids = _run_fts(_build_fts_query(tokens, "AND"))
        if len(and_ids) >= min(pool_size, 10):
            return and_ids

        or_ids = _run_fts(_build_fts_query(tokens, "OR"))
        merged = list(and_ids)
        seen = set(and_ids)
        for cid in or_ids:
            if cid not in seen:
                seen.add(cid)
                merged.append(cid)
                if len(merged) >= pool_size:
                    break
        return merged

    def _fetch_chunk_details_locked(self, chunk_ids: Sequence[int]) -> dict[int, sqlite3.Row]:
        if not chunk_ids:
            return {}
        placeholders = ",".join("?" for _ in chunk_ids)
        rows = self._conn.execute(
            f"SELECT c.id, c.path, c.heading, c.content, f.title, f.tags, "
            f"f.created_at, f.modified_at, f.mtime_ns "
            f"FROM chunks c JOIN files f ON f.path = c.path "
            f"WHERE c.id IN ({placeholders})",
            tuple(chunk_ids),
        ).fetchall()
        return {int(row["id"]): row for row in rows}

    def _fetch_link_summaries_locked(
        self, rel_paths: Sequence[str]
    ) -> dict[str, tuple[int, int, list[str]]]:
        unique_paths = list(dict.fromkeys(rel_paths))
        if not unique_paths:
            return {}

        placeholders = ",".join("?" for _ in unique_paths)
        out_counts: dict[str, int] = {p: 0 for p in unique_paths}
        out_resolved: dict[str, list[str]] = {p: [] for p in unique_paths}
        backlink_sources: dict[str, list[str]] = {p: [] for p in unique_paths}

        out_rows = self._conn.execute(
            f"SELECT source_path, target_path FROM note_links "
            f"WHERE source_path IN ({placeholders}) ORDER BY id ASC",
            tuple(unique_paths),
        ).fetchall()
        for row in out_rows:
            src = str(row["source_path"])
            out_counts[src] = out_counts.get(src, 0) + 1
            tgt = row["target_path"]
            if tgt is not None:
                tgt_str = str(tgt)
                if tgt_str != src:
                    out_resolved.setdefault(src, []).append(tgt_str)

        back_rows = self._conn.execute(
            f"SELECT target_path, source_path FROM note_links "
            f"WHERE target_path IN ({placeholders}) AND source_path != target_path "
            f"ORDER BY id ASC",
            tuple(unique_paths),
        ).fetchall()
        seen_back: dict[str, set[str]] = {p: set() for p in unique_paths}
        for row in back_rows:
            tgt = str(row["target_path"])
            src = str(row["source_path"])
            if src not in seen_back[tgt]:
                seen_back[tgt].add(src)
                backlink_sources[tgt].append(src)

        summaries: dict[str, tuple[int, int, list[str]]] = {}
        for p in unique_paths:
            connected: list[str] = []
            seen_conn: set[str] = set()
            for neighbor in (*out_resolved.get(p, ()), *backlink_sources.get(p, ())):
                if neighbor not in seen_conn:
                    seen_conn.add(neighbor)
                    connected.append(_short_note_name(neighbor))
                    if len(connected) >= 5:
                        break
            summaries[p] = (
                out_counts.get(p, 0),
                len(backlink_sources.get(p, ())),
                connected,
            )
        return summaries

    def _recent_notes_search_locked(
        self,
        *,
        limit: int,
        folder_norm: str | None,
        tag_norm: str | None,
        modified_after: str | None,
        modified_before: str | None,
        created_after: str | None,
        created_before: str | None,
    ) -> list[SearchHit]:
        where_clauses: list[str] = []
        params: list[object] = []
        if modified_after:
            where_clauses.append("modified_at >= ?")
            params.append(modified_after)
        if modified_before:
            where_clauses.append("modified_at != '' AND modified_at <= ?")
            params.append(modified_before)
        if created_after:
            where_clauses.append("created_at >= ?")
            params.append(created_after)
        if created_before:
            where_clauses.append("created_at != '' AND created_at <= ?")
            params.append(created_before)

        where_sql = f"WHERE {' AND '.join(where_clauses)} " if where_clauses else ""
        sql = (
            f"SELECT path, title, tags, created_at, modified_at, mtime_ns "
            f"FROM files {where_sql}"
            f"ORDER BY modified_at DESC, mtime_ns DESC, path ASC"
        )
        rows = self._conn.execute(sql, tuple(params)).fetchall()

        selected_rows: list[sqlite3.Row] = []
        for row in rows:
            rel_path = str(row["path"])
            if not _matches_folder(rel_path, folder_norm):
                continue
            tags = _parse_json_list(str(row["tags"]))
            if not _matches_tag(tags, tag_norm):
                continue
            selected_rows.append(row)
            if len(selected_rows) >= limit:
                break

        if not selected_rows:
            return []

        selected_paths = [str(row["path"]) for row in selected_rows]
        placeholders = ",".join("?" for _ in selected_paths)
        chunk_rows = self._conn.execute(
            f"SELECT path, heading, content, chunk_index FROM chunks "
            f"WHERE path IN ({placeholders}) ORDER BY path ASC, chunk_index ASC",
            tuple(selected_paths),
        ).fetchall()
        first_chunk_by_path: dict[str, sqlite3.Row] = {}
        for crow in chunk_rows:
            cpath = str(crow["path"])
            if cpath not in first_chunk_by_path:
                first_chunk_by_path[cpath] = crow

        link_summaries = self._fetch_link_summaries_locked(selected_paths)
        vault_name = self.vault_path.name
        hits: list[SearchHit] = []
        for idx, row in enumerate(selected_rows):
            rel_path = str(row["path"])
            tags = _parse_json_list(str(row["tags"]))
            crow = first_chunk_by_path.get(rel_path)
            heading = str(crow["heading"]) if crow is not None else ""
            raw_content = str(crow["content"]) if crow is not None else ""
            snippet = _make_snippet(raw_content, (), max_chars=MAX_SNIPPET_CHARS) if raw_content else ""
            out_cnt, back_cnt, connected = link_summaries.get(rel_path, (0, 0, []))
            hits.append(
                SearchHit(
                    path=rel_path,
                    title=str(row["title"]),
                    heading=heading,
                    tags=tags,
                    snippet=snippet,
                    score=round(1.0 / (1.0 + idx), 6),
                    match_type="recent",
                    obsidian_uri=build_obsidian_uri(vault_name, rel_path),
                    created_at=str(row["created_at"] or ""),
                    modified_at=str(row["modified_at"] or ""),
                    links_out_count=out_cnt,
                    backlinks_count=back_cnt,
                    linked_notes=connected,
                )
            )
        return hits

    def search(
        self,
        query: str,
        limit: int = 6,
        folder: str | None = None,
        tag: str | None = None,
        modified_after: str | None = None,
        modified_before: str | None = None,
        created_after: str | None = None,
        created_before: str | None = None,
        sort_by: str = "relevance",
        sync: bool = True,
        max_embed_batches: int | None = 8,
        on_status: Callable[[str], None] | None = None,
    ) -> SearchResult:
        """Run hybrid (FTS5 BM25 + semantic cosine RRF) search over the Obsidian vault."""
        self.speciality_privacy_barrier()
        cleaned_query = (query or "").strip()
        sort_mode = (sort_by or "relevance").strip().casefold()
        if sort_mode not in ("relevance", "recent"):
            sort_mode = "relevance"

        folder_norm = _normalize_folder_filter(folder)
        tag_norm = _normalize_tag_filter(tag)
        mod_after = _normalize_date_filter(modified_after)
        mod_before = _normalize_date_filter(modified_before)
        cre_after = _normalize_date_filter(created_after)
        cre_before = _normalize_date_filter(created_before)
        has_any_filter = bool(folder_norm or tag_norm or mod_after or mod_before or cre_after or cre_before)

        warnings: list[str] = []
        if sync:
            sync_stats = self.sync_index(
                embed=bool(cleaned_query),
                max_embed_batches=max_embed_batches,
                on_progress=on_status,
            )
            if sync_stats.embedding_error:
                warnings.append(f"Embeddings indisponíveis ({sync_stats.embedding_error}); usando busca lexical.")

        with self._lock:
            total_notes, total_chunks, embedded_chunks = self._db_counts_locked()

        if limit <= 0:
            return SearchResult(
                hits=[],
                mode="lexical",
                total_notes=total_notes,
                embedded_chunks=embedded_chunks,
                total_chunks=total_chunks,
                warning=" ".join(warnings) if warnings else None,
            )

        if not cleaned_query:
            if sort_mode == "recent" or has_any_filter:
                if on_status:
                    on_status("Listando notas recentes no vault...")
                with self._lock:
                    recent_hits = self._recent_notes_search_locked(
                        limit=limit,
                        folder_norm=folder_norm,
                        tag_norm=tag_norm,
                        modified_after=mod_after,
                        modified_before=mod_before,
                        created_after=cre_after,
                        created_before=cre_before,
                    )
                return SearchResult(
                    hits=recent_hits,
                    mode="recent",
                    total_notes=total_notes,
                    embedded_chunks=embedded_chunks,
                    total_chunks=total_chunks,
                    warning=" ".join(warnings) if warnings else None,
                )
            return SearchResult(
                hits=[],
                mode="lexical",
                total_notes=total_notes,
                embedded_chunks=embedded_chunks,
                total_chunks=total_chunks,
                warning=" ".join(warnings) if warnings else None,
            )

        if on_status:
            on_status("Pesquisando notas no vault...")

        query_tokens = _extract_query_tokens(cleaned_query)
        pool_size = max(RRF_CANDIDATE_POOL, limit * 4) if sort_mode == "recent" else RRF_CANDIDATE_POOL

        with self._lock:
            lexical_ids = self._lexical_search_locked(
                query_tokens,
                folder_norm,
                tag_norm,
                modified_after=mod_after,
                modified_before=mod_before,
                created_after=cre_after,
                created_before=cre_before,
                pool_size=pool_size,
            )
            (
                chunk_ids,
                paths,
                tags_list,
                created_list,
                modified_list,
                matrix,
            ) = self._ensure_embedding_cache_locked()

        semantic_ids: list[int] = []
        semantic_scores: dict[int, float] = {}
        semantic_active = False

        if matrix is not None and matrix.shape[0] > 0 and self._can_embed():
            try:
                query_vec = self._embed_texts([cleaned_query])[0]
                if query_vec.shape[0] != matrix.shape[1]:
                    raise ValueError(
                        f"Query embedding dim {query_vec.shape[0]} != index dim {matrix.shape[1]}"
                    )
                if float(np.linalg.norm(query_vec)) > 0.0:
                    raw_scores = matrix @ query_vec
                    semantic_active = True

                    if has_any_filter:
                        valid_indices = [
                            idx
                            for idx in range(len(chunk_ids))
                            if _matches_folder(paths[idx], folder_norm)
                            and _matches_tag(tags_list[idx], tag_norm)
                            and _matches_date_filters(
                                created_list[idx],
                                modified_list[idx],
                                modified_after=mod_after,
                                modified_before=mod_before,
                                created_after=cre_after,
                                created_before=cre_before,
                            )
                            and float(raw_scores[idx]) > 0.0
                        ]
                    else:
                        valid_indices = [
                            idx for idx in range(len(chunk_ids)) if float(raw_scores[idx]) > 0.0
                        ]

                    if valid_indices:
                        idx_arr = np.asarray(valid_indices, dtype=np.int64)
                        filtered_scores = raw_scores[idx_arr]
                        top_k = min(pool_size, filtered_scores.size)
                        if top_k < filtered_scores.size:
                            part = np.argpartition(filtered_scores, -top_k)[-top_k:]
                            ordered_local = part[np.argsort(filtered_scores[part])[::-1]]
                        else:
                            ordered_local = np.argsort(filtered_scores)[::-1]

                        for local_pos in ordered_local:
                            orig_idx = int(idx_arr[int(local_pos)])
                            cid = chunk_ids[orig_idx]
                            semantic_ids.append(cid)
                            semantic_scores[cid] = float(raw_scores[orig_idx])
            except Exception as exc:
                warnings.append(f"Busca semântica indisponível ({type(exc).__name__}); usando busca lexical.")
        elif matrix is None or matrix.shape[0] == 0:
            if not warnings and total_chunks > 0:
                warnings.append("Índice sem vetores de embedding; usando busca lexical.")

        lexical_ranks = {cid: rank for rank, cid in enumerate(lexical_ids, start=1)}
        semantic_ranks = {cid: rank for rank, cid in enumerate(semantic_ids, start=1)}

        candidate_ids = list(dict.fromkeys([*lexical_ids, *semantic_ids]))
        scored_candidates: list[tuple[float, float, int, str]] = []

        for cid in candidate_ids:
            r_lex = lexical_ranks.get(cid)
            r_sem = semantic_ranks.get(cid)
            score = 0.0
            if r_lex is not None:
                score += RRF_WEIGHT_LEXICAL / (RRF_K + r_lex)
            if r_sem is not None:
                score += RRF_WEIGHT_SEMANTIC / (RRF_K + r_sem)

            if r_lex is not None and r_sem is not None:
                match_type = "hybrid"
            elif r_sem is not None:
                match_type = "semantic"
            else:
                match_type = "lexical"

            scored_candidates.append((score, semantic_scores.get(cid, 0.0), cid, match_type))

        scored_candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))

        with self._lock:
            details = self._fetch_chunk_details_locked([item[2] for item in scored_candidates])

        if sort_mode == "recent":
            scored_candidates = [item for item in scored_candidates if item[2] in details]
            scored_candidates.sort(
                key=lambda item: (
                    str(details[item[2]]["modified_at"] or ""),
                    int(details[item[2]]["mtime_ns"]),
                    item[0],
                    item[1],
                    -item[2],
                ),
                reverse=True,
            )

        vault_name = self.vault_path.name
        per_note_counts: dict[str, int] = {}
        selected_items: list[tuple[float, str, sqlite3.Row]] = []

        for score, _sem_sim, cid, match_type in scored_candidates:
            row = details.get(cid)
            if row is None:
                continue
            rel_path = str(row["path"])
            if per_note_counts.get(rel_path, 0) >= MAX_CHUNKS_PER_NOTE:
                continue
            per_note_counts[rel_path] = per_note_counts.get(rel_path, 0) + 1
            selected_items.append((score, match_type, row))
            if len(selected_items) >= limit:
                break

        with self._lock:
            link_summaries = self._fetch_link_summaries_locked(
                [str(row["path"]) for _, _, row in selected_items]
            )

        hits: list[SearchHit] = []
        for score, match_type, row in selected_items:
            rel_path = str(row["path"])
            tags = _parse_json_list(str(row["tags"]))
            snippet = _make_snippet(str(row["content"]), query_tokens, max_chars=MAX_SNIPPET_CHARS)
            out_cnt, back_cnt, connected = link_summaries.get(rel_path, (0, 0, []))
            hits.append(
                SearchHit(
                    path=rel_path,
                    title=str(row["title"]),
                    heading=str(row["heading"]),
                    tags=tags,
                    snippet=snippet,
                    score=round(score, 6),
                    match_type=match_type,
                    obsidian_uri=build_obsidian_uri(vault_name, rel_path),
                    created_at=str(row["created_at"] or ""),
                    modified_at=str(row["modified_at"] or ""),
                    links_out_count=out_cnt,
                    backlinks_count=back_cnt,
                    linked_notes=connected,
                )
            )

        if semantic_active and query_tokens:
            mode = "hybrid"
        elif semantic_active:
            mode = "semantic"
        else:
            mode = "lexical"

        return SearchResult(
            hits=hits,
            mode=mode,
            total_notes=total_notes,
            embedded_chunks=embedded_chunks,
            total_chunks=total_chunks,
            warning=" ".join(warnings) if warnings else None,
        )

    def _resolve_note_path(self, raw_path: str) -> tuple[Path, str]:
        self.speciality_privacy_barrier()
        cleaned = (raw_path or "").strip()
        if not cleaned:
            raise ValueError("Note path must not be empty")

        vault_root = self.vault_path.resolve()
        posix_input = cleaned.replace("\\", "/")

        # Reject absolute paths or traversal segments escaping vault_root immediately.
        direct_candidate = Path(posix_input)
        if direct_candidate.is_absolute():
            resolved = direct_candidate.resolve()
            if not resolved.is_relative_to(vault_root):
                raise ValueError(f"Path escapes vault root: {raw_path}")
            if resolved.is_file():
                return resolved, resolved.relative_to(vault_root).as_posix()
            if not posix_input.casefold().endswith(".md"):
                md_candidate = (resolved.parent / (resolved.name + ".md")).resolve()
                if not md_candidate.is_relative_to(vault_root):
                    raise ValueError(f"Path escapes vault root: {raw_path}")
                if md_candidate.is_file():
                    return md_candidate, md_candidate.relative_to(vault_root).as_posix()
            raise FileNotFoundError(f"Note not found: {raw_path}")

        candidate = (vault_root / posix_input).resolve()
        if not candidate.is_relative_to(vault_root):
            raise ValueError(f"Path escapes vault root: {raw_path}")
        if candidate.is_file():
            return candidate, candidate.relative_to(vault_root).as_posix()

        if not posix_input.casefold().endswith(".md"):
            candidate_md = (vault_root / (posix_input + ".md")).resolve()
            if not candidate_md.is_relative_to(vault_root):
                raise ValueError(f"Path escapes vault root: {raw_path}")
            if candidate_md.is_file():
                return candidate_md, candidate_md.relative_to(vault_root).as_posix()

        # Fuzzy unique lookup via indexed files table (path, stem, title, aliases).
        stripped_input = posix_input[:-3] if posix_input.casefold().endswith(".md") else posix_input
        target_norm = _normalize_match_text(stripped_input)
        with self._lock:
            rows = self._conn.execute("SELECT path, title, aliases FROM files").fetchall()

        tiers: list[list[str]] = [[], [], [], []]
        for row in rows:
            rel_path = str(row["path"])
            rel_no_ext = rel_path[:-3] if rel_path.casefold().endswith(".md") else rel_path
            stem = Path(rel_path).stem
            title = str(row["title"])
            aliases = _parse_json_list(str(row["aliases"]))

            if _normalize_match_text(rel_path) == target_norm or _normalize_match_text(rel_no_ext) == target_norm:
                tiers[0].append(rel_path)
            elif _normalize_match_text(stem) == target_norm:
                tiers[1].append(rel_path)
            elif _normalize_match_text(title) == target_norm:
                tiers[2].append(rel_path)
            elif any(_normalize_match_text(a) == target_norm for a in aliases):
                tiers[3].append(rel_path)

        for matches in tiers:
            if len(matches) == 1:
                resolved = (vault_root / matches[0]).resolve()
                if not resolved.is_relative_to(vault_root):
                    raise ValueError(f"Path escapes vault root: {raw_path}")
                if resolved.is_file():
                    return resolved, resolved.relative_to(vault_root).as_posix()
            elif len(matches) > 1:
                raise FileNotFoundError(
                    f"Ambiguous note reference '{raw_path}': {', '.join(matches[:5])}"
                )

        raise FileNotFoundError(f"Note not found: {raw_path}")

    def _fetch_note_links_locked(
        self,
        rel_path: str,
        *,
        include_outgoing: bool = True,
        include_backlinks: bool = True,
        limit: int | None = None,
    ) -> tuple[list[NoteLinkInfo], list[NoteLinkInfo]]:
        vault_name = self.vault_path.name
        outgoing: list[NoteLinkInfo] = []
        backlinks: list[NoteLinkInfo] = []

        if include_outgoing:
            out_rows = self._conn.execute(
                "SELECT nl.target_raw, nl.target_path, nl.alias, nl.heading, "
                "f.title AS target_title, f.created_at AS target_created_at, f.modified_at AS target_modified_at "
                "FROM note_links nl "
                "LEFT JOIN files f ON f.path = nl.target_path "
                "WHERE nl.source_path = ? "
                "ORDER BY nl.id ASC",
                (rel_path,),
            ).fetchall()
            for row in out_rows:
                target_raw = str(row["target_raw"])
                target_path = str(row["target_path"]) if row["target_path"] is not None else None
                if target_path is not None and row["target_title"] is not None:
                    outgoing.append(
                        NoteLinkInfo(
                            path=target_path,
                            target_raw=target_raw,
                            title=str(row["target_title"]),
                            heading=str(row["heading"] or ""),
                            alias=str(row["alias"] or ""),
                            created_at=str(row["target_created_at"] or ""),
                            modified_at=str(row["target_modified_at"] or ""),
                            obsidian_uri=build_obsidian_uri(vault_name, target_path),
                        )
                    )
                else:
                    fallback_title = PurePosixPath(target_raw.replace("\\", "/")).stem or target_raw
                    outgoing.append(
                        NoteLinkInfo(
                            path=None,
                            target_raw=target_raw,
                            title=fallback_title,
                            heading=str(row["heading"] or ""),
                            alias=str(row["alias"] or ""),
                            created_at="",
                            modified_at="",
                            obsidian_uri="",
                        )
                    )
                if limit is not None and limit > 0 and len(outgoing) >= limit:
                    break

        if include_backlinks:
            back_rows = self._conn.execute(
                "SELECT nl.source_path, nl.target_raw, nl.alias, nl.heading, "
                "f.title AS source_title, f.created_at AS source_created_at, f.modified_at AS source_modified_at "
                "FROM note_links nl "
                "JOIN files f ON f.path = nl.source_path "
                "WHERE nl.target_path = ? AND nl.source_path != ? "
                "ORDER BY f.modified_at DESC, f.mtime_ns DESC, nl.source_path ASC, nl.id ASC",
                (rel_path, rel_path),
            ).fetchall()
            seen_sources: set[str] = set()
            for row in back_rows:
                src_path = str(row["source_path"])
                if src_path in seen_sources:
                    continue
                seen_sources.add(src_path)
                backlinks.append(
                    NoteLinkInfo(
                        path=src_path,
                        target_raw=str(row["target_raw"]),
                        title=str(row["source_title"]),
                        heading=str(row["heading"] or ""),
                        alias=str(row["alias"] or ""),
                        created_at=str(row["source_created_at"] or ""),
                        modified_at=str(row["source_modified_at"] or ""),
                        obsidian_uri=build_obsidian_uri(vault_name, src_path),
                    )
                )
                if limit is not None and limit > 0 and len(backlinks) >= limit:
                    break

        return outgoing, backlinks

    def read_note(
        self,
        path: str,
        heading: str | None = None,
        max_chars: int = 6000,
    ) -> NoteContent:
        """Read a note (or a specific heading section) safely from the vault on demand."""
        resolved_path, rel_path = self._resolve_note_path(path)
        if not allowed_source(self.vault_path, rel_path):
            raise FileNotFoundError('Nota indisponível.')
        st = resolved_path.stat()
        raw_bytes = resolved_path.read_bytes()
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        if generated(rel_path, raw_text):
            raise FileNotFoundError('Nota indisponível.')
        parsed = parse_markdown_note(self._safe_links(raw_text, rel_path), fallback_title=resolved_path.stem)
        created_at, modified_at = extract_note_dates(parsed.frontmatter, st)

        if heading is not None and heading.strip():
            section = _extract_section_by_heading(parsed.body, heading)
            if section is None:
                raise ValueError(f"Heading '{heading}' not found in '{rel_path}'")
            selected = section
        else:
            selected = parsed.body.strip()

        total_chars = len(selected)
        truncated = False
        content = selected
        if max_chars > 0 and total_chars > max_chars:
            truncated = True
            suffix = "\n...[truncado]"
            if max_chars > len(suffix) + 10:
                content = selected[: max_chars - len(suffix)].rstrip() + suffix
            else:
                content = selected[:max_chars]

        with self._lock:
            is_indexed = (
                self._conn.execute("SELECT 1 FROM files WHERE path = ?", (rel_path,)).fetchone()
                is not None
            )
            if is_indexed:
                outgoing_links, backlinks = self._fetch_note_links_locked(
                    rel_path, include_outgoing=True, include_backlinks=True
                )
            else:
                index = self._build_link_resolution_index_locked()
                vault_name = self.vault_path.name
                extracted = extract_note_links(parsed.body, frontmatter=parsed.frontmatter)
                outgoing_links = []
                for link in extracted:
                    resolved_target = self._resolve_single_link(rel_path, link.target_raw, index)
                    if resolved_target is not None:
                        frow = self._conn.execute(
                            "SELECT title, created_at, modified_at FROM files WHERE path = ?",
                            (resolved_target,),
                        ).fetchone()
                        outgoing_links.append(
                            NoteLinkInfo(
                                path=resolved_target,
                                target_raw=link.target_raw,
                                title=str(frow["title"]) if frow else PurePosixPath(resolved_target).stem,
                                heading=link.heading,
                                alias=link.alias,
                                created_at=str(frow["created_at"] or "") if frow else "",
                                modified_at=str(frow["modified_at"] or "") if frow else "",
                                obsidian_uri=build_obsidian_uri(vault_name, resolved_target),
                            )
                        )
                    else:
                        fallback_title = PurePosixPath(link.target_raw.replace("\\", "/")).stem or link.target_raw
                        outgoing_links.append(
                            NoteLinkInfo(
                                path=None,
                                target_raw=link.target_raw,
                                title=fallback_title,
                                heading=link.heading,
                                alias=link.alias,
                            )
                        )
                _, backlinks = self._fetch_note_links_locked(
                    rel_path, include_outgoing=False, include_backlinks=True
                )

        return NoteContent(
            path=rel_path,
            title=parsed.title,
            tags=parsed.tags,
            headings=parsed.headings,
            content=content,
            truncated=truncated,
            total_chars=total_chars,
            obsidian_uri=build_obsidian_uri(self.vault_path.name, rel_path),
            created_at=created_at,
            modified_at=modified_at,
            outgoing_links=outgoing_links,
            backlinks=backlinks,
        )

    def get_note_links(
        self,
        path: str,
        direction: str = "both",
        include_2hop: bool = False,
        limit: int = 25,
        sync: bool = True,
    ) -> NoteLinksResult:
        """Return outgoing links, backlinks, and optional 2-hop graph neighbors for a note."""
        dir_norm = (direction or "both").strip().casefold()
        if dir_norm == "incoming":
            dir_norm = "backlinks"
        if dir_norm not in ("both", "outgoing", "backlinks"):
            raise ValueError(
                f"Invalid direction '{direction}'. Expected 'both', 'outgoing', or 'backlinks'."
            )

        if sync:
            self.sync_index(embed=False)

        resolved_path, rel_path = self._resolve_note_path(path)
        if not allowed_source(self.vault_path, rel_path):
            raise FileNotFoundError('Nota indisponível.')
        vault_name = self.vault_path.name
        effective_limit = limit if limit > 0 else 0

        with self._lock:
            file_row = self._conn.execute(
                "SELECT title, created_at, modified_at FROM files WHERE path = ?",
                (rel_path,),
            ).fetchone()
            if file_row is not None:
                title = str(file_row["title"])
                created_at = str(file_row["created_at"] or "")
                modified_at = str(file_row["modified_at"] or "")
            else:
                st = resolved_path.stat()
                raw_text = resolved_path.read_bytes().decode("utf-8", errors="replace")
                parsed = parse_markdown_note(raw_text, fallback_title=resolved_path.stem)
                title = parsed.title
                created_at, modified_at = extract_note_dates(parsed.frontmatter, st)

            include_out = dir_norm in ("both", "outgoing")
            include_back = dir_norm in ("both", "backlinks")

            if effective_limit == 0:
                outgoing_links: list[NoteLinkInfo] = []
                backlinks: list[NoteLinkInfo] = []
                second_hop: list[NoteLinkInfo] = []
            else:
                outgoing_links, backlinks = self._fetch_note_links_locked(
                    rel_path,
                    include_outgoing=include_out,
                    include_backlinks=include_back,
                    limit=effective_limit,
                )

                second_hop = []
                if include_2hop:
                    all_out_1hop, all_back_1hop = self._fetch_note_links_locked(
                        rel_path,
                        include_outgoing=True,
                        include_backlinks=True,
                        limit=None,
                    )
                    direct_all: set[str] = {rel_path}
                    for item in (*all_out_1hop, *all_back_1hop):
                        if item.path is not None:
                            direct_all.add(item.path)

                    frontier: list[str] = []
                    seen_frontier: set[str] = set()
                    source_1hop = (
                        (*outgoing_links, *backlinks)
                        if dir_norm == "both"
                        else (outgoing_links if dir_norm == "outgoing" else backlinks)
                    )
                    for item in source_1hop:
                        if item.path is not None and item.path not in seen_frontier:
                            seen_frontier.add(item.path)
                            frontier.append(item.path)

                    if frontier:
                        placeholders = ",".join("?" for _ in frontier)
                        hop2_paths: list[str] = []
                        seen_hop2: set[str] = set()

                        if include_out:
                            rows_out2 = self._conn.execute(
                                f"SELECT DISTINCT target_path FROM note_links "
                                f"WHERE source_path IN ({placeholders}) AND target_path IS NOT NULL",
                                tuple(frontier),
                            ).fetchall()
                            for r in rows_out2:
                                cand = str(r["target_path"])
                                if cand not in direct_all and cand not in seen_hop2:
                                    seen_hop2.add(cand)
                                    hop2_paths.append(cand)

                        if include_back:
                            rows_back2 = self._conn.execute(
                                f"SELECT DISTINCT source_path FROM note_links "
                                f"WHERE target_path IN ({placeholders})",
                                tuple(frontier),
                            ).fetchall()
                            for r in rows_back2:
                                cand = str(r["source_path"])
                                if cand not in direct_all and cand not in seen_hop2:
                                    seen_hop2.add(cand)
                                    hop2_paths.append(cand)

                        if hop2_paths:
                            h2_placeholders = ",".join("?" for _ in hop2_paths)
                            h2_rows = self._conn.execute(
                                f"SELECT path, title, created_at, modified_at "
                                f"FROM files WHERE path IN ({h2_placeholders}) "
                                f"ORDER BY modified_at DESC, mtime_ns DESC, path ASC "
                                f"LIMIT ?",
                                (*hop2_paths, effective_limit),
                            ).fetchall()
                            for r in h2_rows:
                                p = str(r["path"])
                                second_hop.append(
                                    NoteLinkInfo(
                                        path=p,
                                        target_raw=_short_note_name(p),
                                        title=str(r["title"]),
                                        created_at=str(r["created_at"] or ""),
                                        modified_at=str(r["modified_at"] or ""),
                                        obsidian_uri=build_obsidian_uri(vault_name, p),
                                    )
                                )

        return NoteLinksResult(
            path=rel_path,
            title=title,
            created_at=created_at,
            modified_at=modified_at,
            obsidian_uri=build_obsidian_uri(vault_name, rel_path),
            outgoing_links=outgoing_links,
            backlinks=backlinks,
            second_hop=second_hop,
        )
