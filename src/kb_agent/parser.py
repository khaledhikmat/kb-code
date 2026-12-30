"""Deterministic parsers and normalization helpers for local KB files and kb/index."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

BIDI_CHARS = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"

TIMESTAMP_RE = re.compile(
    r"^(?:"
    r"\d{4}-\d{2}-\d{2}\s+\d{1,2}:\d{2}"
    r"|"
    r"[A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4}\s+at\s+\d{1,2}:\d{2}[\s\u202f\u00a0]*(?:AM|PM)"
    r")$",
    re.IGNORECASE,
)
SEPARATOR_RE = re.compile(r"^\s*={3,}\s*$")
AUTHOR_RE = re.compile(r"^Author\s*:\s*(.*)$", re.IGNORECASE)
DOC_LINK_RE = re.compile(
    r"^\s*[-*]\s+\[(.+?)\]\(https://docs\.google\.com/document/d/([a-zA-Z0-9_-]+)(?:/[^\)]*)?\)(?:\s*[—–-]\s*(.*))?$"
)
SECTION_PATH_RE = re.compile(r"`kb/([a-z_]+)(?:/([a-z_]+))?/`")

SUSPECTED_WORD_PLACEHOLDERS: frozenset[str] = frozenset(
    {"new words", "unresolved words", "untitled"}
)


def strip_bidi(text: str) -> str:
    return text.translate(str.maketrans("", "", BIDI_CHARS))


def normalize_spaces(text: str) -> str:
    text = text.replace("\u202f", " ").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", text).strip()


def canonicalize_timestamp(ts: str) -> str:
    """Normalize supported timestamp formats (ISO `YYYY-MM-DD HH:MM` or `Mon D, YYYY at H:MM AM/PM`) to `YYYY-MM-DD HH:MM`."""
    cleaned = normalize_spaces(strip_bidi(ts))
    for fmt in ("%Y-%m-%d %H:%M", "%b %d, %Y at %I:%M %p", "%B %d, %Y at %I:%M %p"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d %H:%M")
        except ValueError:
            continue
    return cleaned


def unescape_md(text: str) -> str:
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|])", r"\1", text)


def sha256_text(text: str) -> str:
    normalized = normalize_spaces(strip_bidi(text)).lower()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def normalize_arabic_tokens(text: str) -> set[str]:
    text = strip_bidi(text).lower()
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = (
        text.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ة", "ه")
        .replace("ى", "ي")
        .replace("ؤ", "و")
        .replace("ئ", "ي")
    )
    tokens = re.findall(r"[\w\u0600-\u06ff]{2,}", text)
    stopwords = {
        "في", "من", "على", "الى", "عن", "مع", "ان", "أن", "لا", "ما", "هو", "هي",
        "هذا", "هذه", "التي", "الذي", "كان", "بين", "او", "أو", "كل", "قد", "لم",
        "the", "and", "for", "that", "this", "with", "from", "are", "was", "not",
        "have", "has", "its", "into", "but", "they", "their", "our", "you", "your",
    }
    cleaned = set()
    for token in tokens:
        if token.startswith("ال") and len(token) > 3:
            cleaned.add(token[2:])
        if token not in stopwords:
            cleaned.add(token)
    return cleaned


def extract_youtube_id(url: str) -> str | None:
    url = url.strip().strip("`")
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "youtu.be" in host:
        vid = parsed.path.lstrip("/").split("/")[0]
        return vid or None
    if "youtube.com" in host:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            return qs["v"][0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "live", "embed", "v"):
            return parts[1]
    return None


def canonicalize_url(url: str) -> str:
    url = url.strip().strip("`")
    parsed = urlparse(url)
    qs = parse_qs(parsed.query, keep_blank_values=False)
    filtered_qs = {
        k: v
        for k, v in qs.items()
        if not k.lower().startswith("utm_") and k.lower() not in ("fbclid", "gclid", "ref")
    }
    query = urlencode(sorted((k, v[0]) for k, v in filtered_qs.items()))
    path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (parsed.scheme.lower() or "https", parsed.netloc.lower(), path, "", query, "")
    )


def parse_index_markdown(md: str) -> dict[str, Any]:
    last_updated = None
    declared_total = None
    m_lu = re.search(r"\*\*Last Updated:\*\*\s*([^\*\n]+)", md)
    if m_lu:
        last_updated = m_lu.group(1).strip()
    m_te = re.search(r"\*\*Total Entries:\*\*\s*(\d+)", md)
    if m_te:
        declared_total = int(m_te.group(1))

    current_section: str | None = None
    current_category: str | None = None
    entries_by_section: dict[str, list[dict[str, Any]]] = defaultdict(list)
    all_doc_ids: set[str] = set()

    for line in md.splitlines():
        if line.startswith("#"):
            m_sec = SECTION_PATH_RE.search(line)
            if m_sec:
                current_section = m_sec.group(1)
                current_category = m_sec.group(2)
            continue

        m_link = DOC_LINK_RE.match(line)
        if m_link and current_section:
            title = unescape_md(m_link.group(1).strip())
            doc_id = m_link.group(2).strip()
            meta = unescape_md((m_link.group(3) or "").strip())
            all_doc_ids.add(doc_id)

            entry: dict[str, Any] = {
                "title": title,
                "doc_id": doc_id,
                "url": f"https://docs.google.com/document/d/{doc_id}/edit",
                "section": current_section,
                "category": current_category,
                "meta": meta,
            }

            if current_section == "youtube":
                url_match = re.search(r"https?://\S+", meta.replace("`", ""))
                if url_match:
                    entry["video_id"] = extract_youtube_id(url_match.group(0))
            elif current_section in ("thoughts_ar", "thoughts_en", "poetry_ar"):
                entry["timestamp"] = normalize_spaces(meta)
            elif current_section in ("sayings_ar", "sayings_en"):
                m_auth = re.match(r"Author\s*:\s*(.*)$", meta, re.IGNORECASE)
                entry["author"] = (
                    normalize_spaces(m_auth.group(1)) if m_auth else normalize_spaces(meta)
                )
            elif current_section == "articles":
                url_match = re.search(r"https?://\S+", meta.replace("`", ""))
                if url_match:
                    entry["canonical_url"] = canonicalize_url(url_match.group(0))

            entries_by_section[current_section].append(entry)

    actual_total = sum(len(v) for v in entries_by_section.values())
    return {
        "last_updated": last_updated,
        "declared_total": declared_total,
        "actual_total": actual_total,
        "all_doc_ids": all_doc_ids,
        "entries_by_section": dict(entries_by_section),
    }


def parse_timestamped_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    entries: list[dict[str, Any]] = []
    cur_ts: str | None = None
    cur_lines: list[str] = []

    def flush() -> None:
        if cur_ts is not None:
            body = "\n".join(cur_lines).strip()
            if body:
                entries.append(
                    {
                        "timestamp": cur_ts,
                        "text": body,
                        "hash": sha256_text(f"{cur_ts}\n{body}"),
                        "preview": normalize_spaces(body)[:90],
                    }
                )

    for raw_line in lines:
        cleaned = strip_bidi(raw_line).strip()
        if TIMESTAMP_RE.match(cleaned):
            flush()
            cur_ts = normalize_spaces(cleaned)
            cur_lines = []
        elif cur_ts is not None:
            cur_lines.append(strip_bidi(raw_line).rstrip())

    flush()
    return entries


def parse_sayings_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    blocks: list[list[str]] = []
    cur: list[str] = []
    for raw_line in lines:
        if SEPARATOR_RE.match(strip_bidi(raw_line)):
            if any(ln.strip() for ln in cur):
                blocks.append(cur)
            cur = []
        else:
            cur.append(strip_bidi(raw_line).rstrip())
    if any(ln.strip() for ln in cur):
        blocks.append(cur)

    entries: list[dict[str, Any]] = []
    for block in blocks:
        while block and not block[0].strip():
            block.pop(0)
        while block and not block[-1].strip():
            block.pop()
        if not block:
            continue
        author = "Unknown"
        body_lines = block
        m_auth = AUTHOR_RE.match(block[0].strip())
        if m_auth:
            author = normalize_spaces(m_auth.group(1)) or "Unknown"
            body_lines = block[1:]
            while body_lines and not body_lines[0].strip():
                body_lines.pop(0)
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        entries.append(
            {
                "author": author,
                "text": body,
                "hash": sha256_text(f"{author}\n{body}"),
                "preview": normalize_spaces(body)[:90],
            }
        )
    return entries


def parse_line_list(path: Path) -> list[str]:
    if not path.exists():
        return []
    out: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = strip_bidi(raw_line).strip()
        if not line or line.startswith("#"):
            continue
        out.append(line)
    return out
