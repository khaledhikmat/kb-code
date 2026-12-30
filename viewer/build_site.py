#!/usr/bin/env python3
"""Incremental Google Drive KB exporter and static HTML viewer generator.

Reads the `kb/` folder tree in Google Drive via the `gdrive` CLI, incrementally
caches exported Markdown documents locally (skipping unchanged docs based on
Drive's `modifiedTime`), parses bilingual Arabic/English metadata & content,
and emits a self-contained static HTML site in `<kb-dir>/site/`.

The generated site works both:
  1. Directly offline via `file://.../site/index.html` (no server required)
  2. Hosted over HTTP (`--serve`, GitHub Pages, Cloudflare Pages, Netlify, etc.)
"""

from __future__ import annotations

import argparse
import html
import http.server
import json
import os
import random
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    from markdown_it import MarkdownIt as _MarkdownIt
except ImportError:
    _MarkdownIt = None

VIEWER_DIR = Path(__file__).resolve().parent
CODE_ROOT = VIEWER_DIR.parent
DEFAULT_KB_DIR = CODE_ROOT.parent / "assets"
DEFAULT_LOCAL_SITE_DIR = CODE_ROOT / ".local" / "site"
DEFAULT_CACHE_DIR = CODE_ROOT / ".local" / "cache"
ASSETS_DIR = VIEWER_DIR / "assets"
DEFAULT_CONFIG_PATH = VIEWER_DIR / "publish_config.json"

SECTION_ORDER = [
    "youtube",
    "thoughts_ar",
    "thoughts_en",
    "sayings_ar",
    "sayings_en",
    "poetry_ar",
    "words_en",
    "words_ar",
    "articles",
    "pdfs",
]

SECTION_META: dict[str, dict[str, Any]] = {
    "youtube": {
        "label": "YouTube Summaries",
        "label_ar": "ملخصات يوتيوب",
        "icon": "play",
        "categorized": True,
        "default_lang": "ar",
        "description": "Structured summaries of talks, lectures, and podcasts.",
    },
    "thoughts_ar": {
        "label": "Arabic Thoughts",
        "label_ar": "خواطر وأفكار",
        "icon": "feather",
        "categorized": True,
        "default_lang": "ar",
        "description": "Personal reflections and conceptual notes in Arabic.",
    },
    "thoughts_en": {
        "label": "English Thoughts",
        "label_ar": "أفكار بالإنجليزية",
        "icon": "feather",
        "categorized": True,
        "default_lang": "en",
        "description": "Personal reflections and notes in English.",
    },
    "sayings_ar": {
        "label": "Arabic Sayings",
        "label_ar": "أقوال وحكم",
        "icon": "quote",
        "categorized": False,
        "default_lang": "ar",
        "description": "Curated Arabic quotes, aphorisms, and wisdom.",
    },
    "sayings_en": {
        "label": "English Sayings",
        "label_ar": "أقوال بالإنجليزية",
        "icon": "quote",
        "categorized": False,
        "default_lang": "en",
        "description": "Curated English quotes and passages.",
    },
    "poetry_ar": {
        "label": "Arabic Poetry",
        "label_ar": "شعر عربي",
        "icon": "book",
        "categorized": False,
        "default_lang": "ar",
        "description": "Preserved Arabic poems and verses.",
    },
    "words_en": {
        "label": "English Vocabulary",
        "label_ar": "مفردات إنجليزية",
        "icon": "lexicon",
        "categorized": False,
        "default_lang": "en",
        "description": "English words & idioms with Arabic translations and usage.",
    },
    "words_ar": {
        "label": "Arabic Vocabulary",
        "label_ar": "مفردات عربية",
        "icon": "lexicon",
        "categorized": False,
        "default_lang": "ar",
        "description": "Arabic vocabulary with English translations and nuance.",
    },
    "articles": {
        "label": "Articles",
        "label_ar": "مقالات",
        "icon": "article",
        "categorized": True,
        "default_lang": "en",
        "description": "Summaries and notes from web articles.",
    },
    "pdfs": {
        "label": "PDFs & Papers",
        "label_ar": "كتب وأوراق",
        "icon": "file",
        "categorized": True,
        "default_lang": "en",
        "description": "Summaries of books, papers, and PDF documents.",
    },
}

CATEGORY_ORDER = ["concepts", "strategy", "history", "general"]
CATEGORY_LABELS = {
    "concepts": {"en": "Concepts", "ar": "مفاهيم"},
    "strategy": {"en": "Strategy", "ar": "استراتيجية"},
    "history": {"en": "History", "ar": "تاريخ"},
    "general": {"en": "General", "ar": "عام"},
}

BIDI_CHARS = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff"

_MD_RENDERER = (
    _MarkdownIt("commonmark", {"html": False, "linkify": False, "typographer": False}).enable(
        ["table", "strikethrough"]
    )
    if _MarkdownIt is not None
    else None
)

_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_UL_RE = re.compile(r"^([ \t]*)[*\-+]\s+(.*)$")
_OL_RE = re.compile(r"^([ \t]*)\d+\\?\.\s+(.*)$")


def _render_inline_stdlib(text: str) -> str:
    """Render inline Markdown (code, links, bold, italic, strikethrough, escapes) using stdlib only."""
    tokens: list[str] = []

    def _stash(val: str) -> str:
        idx = len(tokens)
        tokens.append(val)
        return f"\x00TOK{idx}\x00"

    # 1. Preserve inline code spans first
    def _code_sub(m: re.Match[str]) -> str:
        return _stash(f"<code>{html.escape(m.group(1))}</code>")

    text = re.sub(r"`([^`\n]+)`", _code_sub, text)

    # 2. Preserve Markdown links [label](url)
    def _link_sub(m: re.Match[str]) -> str:
        label = _render_inline_stdlib(m.group(1))
        url = html.escape(unescape_gdocs_md(m.group(2).strip()), quote=True)
        return _stash(f'<a href="{url}">{label}</a>')

    text = re.sub(r"\[([^\]]+)\]\((https?://[^\s\)]+)\)", _link_sub, text)

    # 3. Preserve backslash-escaped punctuation as literal characters
    def _esc_sub(m: re.Match[str]) -> str:
        return _stash(html.escape(m.group(1)))

    text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|:~])", _esc_sub, text)

    # 4. Escape raw HTML in remaining text
    text = html.escape(text)

    # 5. Bold, italic, strikethrough
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__(.+?)__", r"<strong>\1</strong>", text)
    text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)
    text = re.sub(r"(?<!\*)\*([^\s*](?:[^*]*[^\s*])?)\*(?!\*)", r"<em>\1</em>", text)
    text = re.sub(r"(?<!\w)_([^\s_](?:[^_]*[^\s_])?)_(?!\w)", r"<em>\1</em>", text)

    # 6. Restore stashed HTML tokens
    for _ in range(3):
        if "\x00TOK" not in text:
            break
        text = re.sub(r"\x00TOK(\d+)\x00", lambda m: tokens[int(m.group(1))], text)

    return text


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _stdlib_render_markdown(md_text: str) -> str:
    """Zero-dependency pure-stdlib Markdown-to-HTML renderer (headings, tables, lists, quotes, breaks)."""
    lines = md_text.replace("\r\n", "\n").splitlines()
    out: list[str] = []
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Blank line
        if not stripped:
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            out.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
            continue

        # Horizontal rule
        if re.match(r"^(?:---+|\*\*\*+|___+)$", stripped):
            out.append("<hr />")
            i += 1
            continue

        # Heading
        hm = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if hm:
            lvl = len(hm.group(1))
            out.append(f"<h{lvl}>{_render_inline_stdlib(hm.group(2).strip())}</h{lvl}>")
            i += 1
            continue

        # Table (header row + separator row)
        if "|" in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(f"<th>{_render_inline_stdlib(h)}</th>" for h in headers)
            body_rows = []
            for r in rows:
                tds = "".join(f"<td>{_render_inline_stdlib(c)}</td>" for c in r)
                body_rows.append(f"<tr>{tds}</tr>")
            out.append(f"<table><thead><tr>{th_html}</tr></thead><tbody>{''.join(body_rows)}</tbody></table>")
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append(f"<blockquote>{_stdlib_render_markdown(chr(10).join(q_lines))}</blockquote>")
            continue

        # Unordered or ordered list
        if _UL_RE.match(line) or _OL_RE.match(line):
            is_ol = bool(_OL_RE.match(line))
            tag = "ol" if is_ol else "ul"
            pat = _OL_RE if is_ol else _UL_RE
            items: list[str] = []
            while i < n:
                m = pat.match(lines[i])
                if not m:
                    break
                item_lines = [m.group(2)]
                i += 1
                # Collect indented continuation lines (e.g. Arabic translation below English example)
                while i < n and lines[i].strip() and not _UL_RE.match(lines[i]) and not _OL_RE.match(lines[i]):
                    if lines[i].startswith(("  ", "\t")) or (item_lines[-1].endswith("  ")):
                        item_lines.append(lines[i].strip())
                        i += 1
                    else:
                        break
                joined = "<br />".join(_render_inline_stdlib(il.rstrip()) for il in item_lines)
                items.append(f"<li>{joined}</li>")
                # Skip a single blank line if the list continues right after
                if i < n and not lines[i].strip() and i + 1 < n and pat.match(lines[i + 1]):
                    i += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue

        # Paragraph (preserve trailing two-space hard breaks as <br />)
        p_lines: list[str] = []
        while i < n:
            cur = lines[i]
            cs = cur.strip()
            if not cs:
                break
            if (
                cs.startswith(("```", ">"))
                or re.match(r"^#{1,6}\s+", cs)
                or re.match(r"^(?:---+|\*\*\*+|___+)$", cs)
                or _UL_RE.match(cur)
                or _OL_RE.match(cur)
                or ("|" in cur and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            p_lines.append(cur)
            i += 1
        rendered_p: list[str] = []
        for idx_p, pl in enumerate(p_lines):
            has_br = pl.endswith("  ")
            rendered_p.append(_render_inline_stdlib(pl.strip()))
            if idx_p < len(p_lines) - 1:
                rendered_p.append("<br />" if has_br else "\n")
        out.append(f"<p>{''.join(rendered_p)}</p>")

    return "\n".join(out)


def render_markdown(md_text: str) -> str:
    if _MD_RENDERER is not None:
        return _MD_RENDERER.render(md_text)
    return _stdlib_render_markdown(md_text)


def strip_bidi(text: str) -> str:
    return text.translate(str.maketrans("", "", BIDI_CHARS))


def unescape_gdocs_md(text: str) -> str:
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|:])", r"\1", text)


def normalize_for_search(text: str) -> str:
    """Normalize Arabic & English text for forgiving client-side search."""
    text = strip_bidi(text).lower()
    # Strip Arabic tashkeel / combining diacritical marks
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    text = (
        text.replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ٱ", "ا")
        .replace("ة", "ه")
        .replace("ى", "ي")
        .replace("ؤ", "و")
        .replace("ئ", "ي")
        .replace("ـ", "")
    )
    text = re.sub(r"\s+", " ", text).strip()
    return text


def detect_lang(text: str, default_lang: str = "en") -> str:
    ar_chars = len(re.findall(r"[\u0600-\u06FF]", text))
    lat_chars = len(re.findall(r"[A-Za-z]", text))
    if ar_chars == 0 and lat_chars == 0:
        return default_lang
    if ar_chars >= lat_chars * 0.6 and ar_chars >= 12:
        return "ar"
    if lat_chars > ar_chars * 1.5:
        return "en"
    return default_lang


def extract_youtube_id(url: str | None) -> str | None:
    if not url:
        return None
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


def run_gdrive_with_retry(cmd: list[str], max_retries: int = 7) -> str:
    """Run a gdrive CLI command with exponential backoff on rate limits."""
    delay = 1.5
    for attempt in range(max_retries):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            return res.stdout
        err = (res.stderr or res.stdout or "").strip()
        is_rate_limit = any(
            tok in err.lower()
            for tok in ("rate_limit_exceeded", "ratelimitexceeded", "quota exceeded", "429", "userratelimitexceeded", "backenderror", "503", "500")
        )
        if is_rate_limit and attempt < max_retries - 1:
            sleep_s = min(45.0, delay * (1.8 ** attempt) + random.uniform(0.3, 1.5))
            print(f"  [rate-limit] retrying in {sleep_s:.1f}s ({attempt + 1}/{max_retries - 1})...", file=sys.stderr, flush=True)
            time.sleep(sleep_s)
            continue
        raise RuntimeError(f"Command failed ({' '.join(cmd)}): {err}")
    raise RuntimeError(f"Command exhausted retries: {' '.join(cmd)}")


_DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
_THREAD_LOCAL = threading.local()
_ACTIVE_KB_DIR: Path = DEFAULT_KB_DIR


def _resolve_token_path(kb_dir: Path | None = None) -> Path:
    env_tok = (os.getenv("KB_GOOGLE_TOKEN") or "").strip()
    if env_tok:
        return Path(env_tok).expanduser()
    code_tok = CODE_ROOT / "token.json"
    if code_tok.exists():
        return code_tok
    base = kb_dir or _ACTIVE_KB_DIR
    return base / "kb_agent" / "token.json"


def _load_drive_api_creds(kb_dir: Path | None = None) -> Any | None:
    """Return valid google.oauth2.credentials.Credentials if token.json & googleapiclient are available."""
    token_path = _resolve_token_path(kb_dir)
    if not token_path.exists():
        return None
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        import googleapiclient.discovery  # noqa: F401
    except ImportError:
        return None

    creds = Credentials.from_authorized_user_file(str(token_path), _DRIVE_SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_path.write_text(creds.to_json(), encoding="utf-8")
        else:
            return None
    return creds


def _get_thread_drive_service(kb_dir: Path | None = None) -> Any | None:
    """Return a thread-local Google Drive API v3 client (httplib2 is not thread-safe across threads)."""
    svc = getattr(_THREAD_LOCAL, "drive_service", None)
    if svc is not None:
        return svc
    creds = _load_drive_api_creds(kb_dir)
    if creds is None:
        return None
    from googleapiclient.discovery import build

    svc = build("drive", "v3", credentials=creds, cache_discovery=False)
    _THREAD_LOCAL.drive_service = svc
    return svc


def _list_drive_children_api(svc: Any, parent_id: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    page_token: str | None = None
    q = f"'{parent_id}' in parents and trashed = false"
    while True:
        resp = (
            svc.files()
            .list(
                q=q,
                spaces="drive",
                fields="nextPageToken, files(id, name, mimeType, modifiedTime, createdTime)",
                pageSize=1000,
                pageToken=page_token,
            )
            .execute()
        )
        results.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return results


def discover_drive_kb(kb_folder_id: str | None = None, kb_dir: Path | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Walk the Google Drive `kb/` folder tree and return all document records."""
    svc = _get_thread_drive_service(kb_dir)
    if svc is not None:
        if not kb_folder_id:
            resp = (
                svc.files()
                .list(
                    q="name = 'kb' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
                    spaces="drive",
                    fields="files(id, name)",
                    pageSize=10,
                )
                .execute()
            )
            folders = resp.get("files", [])
            if not folders:
                raise RuntimeError("Could not find 'kb' folder in Google Drive.")
            kb_folder_id = folders[0]["id"]

        root_items = _list_drive_children_api(svc, kb_folder_id)
        docs: list[dict[str, Any]] = []
        section_folders = [
            (item.get("name", ""), item["id"])
            for item in root_items
            if item.get("mimeType") == "application/vnd.google-apps.folder"
        ]
        for section, fid in sorted(section_folders):
            for child in _list_drive_children_api(svc, fid):
                cmime = child.get("mimeType", "")
                cname = child.get("name", "")
                if cmime == "application/vnd.google-apps.folder":
                    for sub in _list_drive_children_api(svc, child["id"]):
                        if sub.get("mimeType") == "application/vnd.google-apps.document":
                            docs.append(
                                {
                                    "id": sub["id"],
                                    "name": sub["name"],
                                    "section": section,
                                    "category": cname,
                                    "modifiedTime": sub.get("modifiedTime", ""),
                                    "createdTime": sub.get("createdTime", ""),
                                }
                            )
                elif cmime == "application/vnd.google-apps.document":
                    docs.append(
                        {
                            "id": child["id"],
                            "name": cname,
                            "section": section,
                            "category": None,
                            "modifiedTime": child.get("modifiedTime", ""),
                            "createdTime": child.get("createdTime", ""),
                        }
                    )
        return kb_folder_id, docs

    if not kb_folder_id:
        raw = run_gdrive_with_retry(["gdrive", "readonly", "search", "--name-exact", "kb", "--json"])
        items = json.loads(raw) or []
        folders = [x for x in items if x.get("mimeType") == "application/vnd.google-apps.folder"]
        if not folders:
            raise RuntimeError("Could not find 'kb' folder in Google Drive.")
        kb_folder_id = folders[0]["id"]

    root_items = json.loads(
        run_gdrive_with_retry(["gdrive", "readonly", "ls", kb_folder_id, "--max", "0", "--json"])
    ) or []

    docs = []
    section_folders = []

    for item in root_items:
        mime = item.get("mimeType", "")
        name = item.get("name", "")
        if mime == "application/vnd.google-apps.folder":
            section_folders.append((name, item["id"]))

    for section, fid in sorted(section_folders):
        children = json.loads(
            run_gdrive_with_retry(["gdrive", "readonly", "ls", fid, "--max", "0", "--json"])
        ) or []
        for child in children:
            cmime = child.get("mimeType", "")
            cname = child.get("name", "")
            if cmime == "application/vnd.google-apps.folder":
                sub_items = json.loads(
                    run_gdrive_with_retry(["gdrive", "readonly", "ls", child["id"], "--max", "0", "--json"])
                ) or []
                for sub in sub_items:
                    if sub.get("mimeType") == "application/vnd.google-apps.document":
                        docs.append(
                            {
                                "id": sub["id"],
                                "name": sub["name"],
                                "section": section,
                                "category": cname,
                                "modifiedTime": sub.get("modifiedTime", ""),
                                "createdTime": sub.get("createdTime", ""),
                            }
                        )
            elif cmime == "application/vnd.google-apps.document":
                docs.append(
                    {
                        "id": child["id"],
                        "name": cname,
                        "section": section,
                        "category": None,
                        "modifiedTime": child.get("modifiedTime", ""),
                        "createdTime": child.get("createdTime", ""),
                    }
                )

    return kb_folder_id, docs


def export_doc_markdown(doc_id: str, dest_path: Path) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".md.tmp")
    svc = _get_thread_drive_service()
    try:
        if svc is not None:
            delay = 1.5
            for attempt in range(7):
                try:
                    data = svc.files().export(fileId=doc_id, mimeType="text/markdown").execute()
                    md_text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
                    tmp_path.write_text(md_text, encoding="utf-8")
                    tmp_path.replace(dest_path)
                    return
                except Exception as exc:
                    err = str(exc).lower()
                    if any(t in err for t in ("429", "500", "503", "ratelimit", "quota")) and attempt < 6:
                        time.sleep(min(45.0, delay * (1.8 ** attempt) + random.uniform(0.3, 1.5)))
                        continue
                    raise
        run_gdrive_with_retry(["gdrive", "readonly", "export", doc_id, str(tmp_path), "--format", "md"])
        tmp_path.replace(dest_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def sync_docs_to_cache(
    docs: list[dict[str, Any]],
    cache_dir: Path,
    force: bool = False,
    workers: int = 3,
    delay_between: float = 0.15,
) -> dict[str, Any]:
    """Incrementally export new or modified Google Docs to cache_dir/docs/."""
    docs_dir = cache_dir / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = cache_dir / "manifest.json"

    old_manifest: dict[str, Any] = {}
    if manifest_path.exists():
        try:
            old_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            old_manifest = {}

    old_docs: dict[str, dict[str, Any]] = old_manifest.get("docs", {})
    to_fetch: list[dict[str, Any]] = []
    cached_count = 0

    for d in docs:
        did = d["id"]
        md_file = docs_dir / f"{did}.md"
        prev = old_docs.get(did)
        if not force and prev and prev.get("modifiedTime") == d["modifiedTime"] and md_file.exists():
            cached_count += 1
        else:
            to_fetch.append(d)

    print(f"Drive KB: {len(docs)} documents total ({cached_count} cached, {len(to_fetch)} to export).", flush=True)

    # Save current manifest progressively so an interrupted export never loses progress
    live_docs = dict(old_docs)
    failed: list[tuple[str, str]] = []

    def _save_manifest() -> None:
        manifest_path.write_text(
            json.dumps(
                {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "docs": live_docs,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _worker(doc: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        if delay_between > 0:
            time.sleep(delay_between + random.uniform(0, 0.1))
        try:
            export_doc_markdown(doc["id"], docs_dir / f"{doc['id']}.md")
            return doc, None
        except Exception as exc:
            return doc, str(exc)

    if to_fetch:
        completed = 0
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = [pool.submit(_worker, d) for d in to_fetch]
            for fut in as_completed(futs):
                doc, err = fut.result()
                completed += 1
                if err:
                    failed.append((doc["name"], err))
                    print(f"  [{completed}/{len(to_fetch)}] FAILED {doc['name']}: {err}", file=sys.stderr, flush=True)
                else:
                    live_docs[doc["id"]] = doc
                    if completed % 15 == 0 or completed == len(to_fetch):
                        print(f"  [{completed}/{len(to_fetch)}] exported...", flush=True)
                        _save_manifest()

    # Keep only active Drive doc IDs in manifest (clean up deleted docs)
    active_ids = {d["id"] for d in docs}
    final_docs = {}
    for d in docs:
        if d["id"] in live_docs or (docs_dir / f"{d['id']}.md").exists():
            final_docs[d["id"]] = d
    live_docs = final_docs
    _save_manifest()

    # Remove stale cached files no longer in Drive
    for f in docs_dir.glob("*.md"):
        if f.stem not in active_ids:
            f.unlink(missing_ok=True)

    return {"exported": len(to_fetch) - len(failed), "cached": cached_count, "failed": failed}


def clean_md_cell(val: str) -> str:
    val = unescape_gdocs_md(strip_bidi(val)).strip()
    # Unwrap markdown link if whole cell is [text](url)
    m = re.match(r"^\[(.+?)\]\((https?://[^\s\)]+)\)$", val)
    if m:
        return m.group(2)
    val = val.strip("`").strip()
    return val


def parse_document_markdown(raw_md: str, doc_record: dict[str, Any]) -> dict[str, Any]:
    """Parse Google Docs exported Markdown into structured metadata + clean HTML body."""
    md = strip_bidi(raw_md).replace("\r\n", "\n")
    # Strip stray literal or escaped <div dir="rtl"> / </div> wrappers from earlier imports
    md = re.sub(r"\\?<div\s+dir=[\"'](?:rtl|ltr)[\"']\s*\\?>", "", md, flags=re.IGNORECASE)
    md = re.sub(r"\\?</div\s*\\?>", "", md, flags=re.IGNORECASE)
    md = md.strip()
    lines = md.splitlines()

    section = doc_record["section"]
    category = doc_record.get("category")
    title = doc_record["name"].strip()

    meta: dict[str, str] = {}
    idx = 0

    # Skip leading blank lines
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    # Strip leading H1 title if it matches or is the document title
    if idx < len(lines) and lines[idx].startswith("# "):
        h1_raw = lines[idx][2:].strip()
        h1_clean = unescape_gdocs_md(re.sub(r"^\*\*(.*)\*\*$", r"\1", h1_raw).strip())
        if h1_clean:
            title = h1_clean
        idx += 1

    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    # Case 1: Metadata Markdown table right below H1 (YouTube, PDFs, Articles, Words)
    if idx < len(lines) and lines[idx].lstrip().startswith("|"):
        table_end = idx
        table_rows: list[list[str]] = []
        while table_end < len(lines) and lines[table_end].lstrip().startswith("|"):
            row_line = lines[table_end].strip()
            cells = [c.strip() for c in row_line.strip("|").split("|")]
            table_rows.append(cells)
            table_end += 1

        # Verify this is a 2-column metadata table
        is_meta_table = False
        if len(table_rows) >= 3 and len(table_rows[0]) == 2:
            hdr0 = unescape_gdocs_md(re.sub(r"\*+", "", table_rows[0][0]).strip()).lower()
            hdr_match = any(
                tok in hdr0
                for tok in ("بيان", "metadata", "field", "حقل", "معلومة", "بيانات", "تفاصيل", "عنصر")
            )
            # Or check if at least 2 body rows have known metadata keys
            known_row_hits = 0
            for row in table_rows[2:]:
                if len(row) >= 2:
                    rk = unescape_gdocs_md(re.sub(r"\*+", "", row[0]).strip()).lower()
                    if any(
                        t in rk
                        for t in (
                            "إنشاء", "نشر", "مدة", "قناة", "رابط", "يوتيوب", "تصنيف", "مجلد", "مصدر",
                            "created", "publish", "duration", "channel", "youtube", "source", "folder", "category", "author",
                        )
                    ):
                        known_row_hits += 1
            if hdr_match or known_row_hits >= 2:
                is_meta_table = True

        if is_meta_table:
            for row in table_rows[2:]:
                if len(row) < 2:
                    continue
                k = unescape_gdocs_md(re.sub(r"\*+", "", row[0]).strip()).lower()
                v = clean_md_cell(row[1])
                if not v:
                    continue
                if "إنشاء" in k or k == "created":
                    meta["created"] = v
                elif "نشر" in k or "publish" in k:
                    meta["publish_date"] = v
                elif "مدة" in k or "duration" in k:
                    meta["duration"] = v
                elif "قناة" in k or "channel" in k:
                    meta["channel"] = v
                elif "يوتيوب" in k or "youtube" in k or "source url" in k or "رابط" in k:
                    meta["source_url"] = v
                elif k == "source" or "المصدر" in k or "مصدر" in k:
                    meta["source"] = v
                elif "تصنيف" in k or k == "category":
                    meta["category"] = v
                elif "مجلد" in k or k == "folder":
                    meta["folder"] = v
                elif "مؤلف" in k or k == "author":
                    meta["author"] = v
                elif "translation" in k or "الترجمة" in k or "ترجمة" in k:
                    meta["translation"] = v
                elif "part of speech" in k or "نوع الكلمة" in k:
                    meta["pos"] = v
            idx = table_end

    # Case 2: Inline/multiline metadata block (Thoughts, Poetry, Sayings, Words)
    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    meta_line_re = re.compile(
        r"^(?:[\*\-]\s+)?(?:\*\*)?(Created|Original Timestamp|Author|Source|Folder|Category|Date|التاريخ(?:\s*\([^)]*\))?|تاريخ الإنشاء|تاريخ نشر الفيديو|المدة|القناة|رابط اليوتيوب|الرابط المرجعي|التصنيف|المؤلف|المصدر)(?:\*\*\s*:\s*|:\s*\*\*\s*|:\s*)(.*)$",
        re.IGNORECASE,
    )
    if idx < len(lines):
        probe_end = idx
        consumed_meta = False
        while probe_end < len(lines):
            cur = lines[probe_end].strip()
            if not cur:
                # Peek ahead: if next non-empty line is also metadata, keep consuming!
                look = probe_end + 1
                while look < len(lines) and not lines[look].strip():
                    look += 1
                if consumed_meta and look < len(lines) and meta_line_re.match(lines[look].strip()):
                    probe_end = look
                    continue
                if consumed_meta:
                    probe_end += 1
                break
            # Check for multi-key single line: "**Created:** ... **Author:** ..." (EN or AR)
            inline_pairs = re.findall(
                r"\*\*(Created|Original Timestamp|Author|Source|Folder|Category|تاريخ الإنشاء|التوقيت الأصلي|القائل|المؤلف|المصدر|المجلد|التصنيف):\*\*\s*(.+?)(?=\s+\*\*(?:Created|Original Timestamp|Author|Source|Folder|Category|تاريخ الإنشاء|التوقيت الأصلي|القائل|المؤلف|المصدر|المجلد|التصنيف):\*\*|$)",
                cur,
                re.IGNORECASE,
            )
            if inline_pairs:
                ar_key_map = {
                    "تاريخ الإنشاء": "created",
                    "التوقيت الأصلي": "original_timestamp",
                    "القائل": "author",
                    "المؤلف": "author",
                    "المصدر": "source",
                    "المجلد": "folder",
                    "التصنيف": "category",
                }
                for k, v in inline_pairs:
                    key = ar_key_map.get(k.strip(), k.lower().replace(" ", "_"))
                    meta[key] = unescape_gdocs_md(v.strip().strip("`"))
                consumed_meta = True
                probe_end += 1
                continue
            m = meta_line_re.match(cur)
            if m:
                raw_k = m.group(1).strip().lower()
                val = clean_md_cell(re.sub(r"^\*\*|\*\*$", "", m.group(2).strip()))
                if "إنشاء" in raw_k or raw_k.startswith("التاريخ") or raw_k == "created":
                    key = "created"
                elif "نشر" in raw_k:
                    key = "publish_date"
                elif "مدة" in raw_k:
                    key = "duration"
                elif "قناة" in raw_k:
                    key = "channel"
                elif "يوتيوب" in raw_k or "رابط" in raw_k:
                    key = "source_url"
                elif "تصنيف" in raw_k or raw_k == "category":
                    key = "category"
                elif "مؤلف" in raw_k or raw_k == "author":
                    key = "author"
                elif "مصدر" in raw_k or raw_k == "source":
                    key = "source"
                else:
                    key = raw_k.replace(" ", "_")
                if val:
                    meta[key] = val
                consumed_meta = True
                probe_end += 1
                continue
            break
        if consumed_meta:
            idx = probe_end

    while idx < len(lines) and not lines[idx].strip():
        idx += 1

    body_md = "\n".join(lines[idx:]).strip()

    # Clean up Google Docs exported heading bolding: "# **Heading**" -> "## Heading"
    cleaned_body_lines: list[str] = []
    headings: list[dict[str, Any]] = []
    heading_counter = 0

    for line in body_md.splitlines():
        hm = re.match(r"^(#{1,4})\s+(.*)$", line)
        if hm:
            hashes, htext = hm.group(1), hm.group(2).strip()
            # Unwrap redundant **...** around entire heading
            htext = re.sub(r"^\*\*(.*)\*\*$", r"\1", htext).strip()
            # Demote body H1 -> H2 so page title remains the only H1
            level = len(hashes)
            if level == 1:
                level = 2
            heading_counter += 1
            hid = f"h-{heading_counter}"
            headings.append({"id": hid, "level": level, "text": unescape_gdocs_md(htext)})
            cleaned_body_lines.append(f"{'#' * level} {htext}")
        else:
            cleaned_body_lines.append(line)

    body_md_clean = "\n".join(cleaned_body_lines)
    # Fix Google Docs escaped/spaced bold markers (e.g., "\*\*text \*\*" or "**text **")
    body_md_clean = re.sub(r"\\\*\\\*([^\n*]+?)\s*\\\*\\\*", lambda m: f"**{m.group(1).strip()}**", body_md_clean)
    body_md_clean = re.sub(r"\*\*([^\n*]+?)[ \t]+\*\*", r"**\1** ", body_md_clean)

    # Extract concise translation snippet & part of speech for words_en / words_ar
    translation = meta.get("translation", "")
    pos = meta.get("pos", "")
    if section in ("words_en", "words_ar"):
        if not translation:
            m_tr = re.search(
                r"(?:Arabic Translation|English Translation|الترجمة)\s*:?\*\*\s*(?:\|\s*)?([^|\n]+)",
                body_md_clean,
                re.IGNORECASE,
            )
            if not m_tr:
                m_tr = re.search(
                    r"\|\s*\*?\*?(?:Arabic Translation|English Translation|الترجمة)\*?\*?\s*\|\s*([^|\n]+?)\s*\|",
                    body_md_clean,
                    re.IGNORECASE,
                )
            if m_tr:
                translation = unescape_gdocs_md(m_tr.group(1).strip().strip("*| "))
        if not pos:
            m_pos = re.search(
                r"(?:Part of Speech|نوع الكلمة)\s*:?\*\*\s*(?:\|\s*)?([^|\n]+)",
                body_md_clean,
                re.IGNORECASE,
            )
            if not m_pos:
                m_pos = re.search(
                    r"\|\s*\*?\*?(?:Part of Speech|نوع الكلمة)\*?\*?\s*\|\s*([^|\n]+?)\s*\|",
                    body_md_clean,
                    re.IGNORECASE,
                )
            if m_pos:
                pos = unescape_gdocs_md(m_pos.group(1).strip().strip("*| "))
        # Strip inline markdown emphasis markers from short card metadata
        translation = re.sub(r"\*+([^*]+?)\*+", r"\1", translation).replace("*", "").strip()
        pos = re.sub(r"\*+([^*]+?)\*+", r"\1", pos).replace("*", "").strip()

    # Fallback: extract YouTube URL from body if not captured in header table
    if section == "youtube" and not meta.get("source_url"):
        m_yt = re.search(r"https?://(?:www\.)?(?:youtube\.com/watch\?v=[^\s\)\]>]+|youtu\.be/[^\s\)\]>]+)", raw_md)
        if m_yt:
            meta["source_url"] = unescape_gdocs_md(m_yt.group(0))

    # Drive folder category is authoritative (avoid localized labels like "استراتيجية (Strategy)")
    resolved_category = category or (meta.get("category") if meta.get("category") in CATEGORY_ORDER else None)

    # Render Markdown -> HTML
    body_html = render_markdown(body_md_clean)

    # Inject heading IDs in order for Table of Contents jump links
    if headings:
        h_iter = iter(headings)

        def _add_hid(match: re.Match[str]) -> str:
            try:
                h = next(h_iter)
                return f"<{match.group(1)} id=\"{h['id']}\">"
            except StopIteration:
                return match.group(0)

        body_html = re.sub(r"<(h[2-4])>", _add_hid, body_html)

    # Make external links open safely in new tab
    body_html = re.sub(
        r'<a href="(https?://[^"]+)"',
        r'<a href="\1" target="_blank" rel="noopener noreferrer"',
        body_html,
    )

    # Plain text for excerpt & full-text search
    plain_text = html.unescape(re.sub(r"<[^>]+>", " ", body_html))
    plain_text = re.sub(r"\s+", " ", plain_text).strip()

    # Build a clean excerpt
    excerpt = plain_text[:220].strip()
    if len(plain_text) > 220:
        excerpt = excerpt.rsplit(" ", 1)[0] + "…"

    # Language detection
    default_lang = SECTION_META.get(section, {}).get("default_lang", "en")
    if section in ("thoughts_ar", "poetry_ar", "sayings_ar"):
        lang = "ar"
    elif section in ("thoughts_en", "sayings_en", "words_en"):
        lang = "en"
    else:
        lang = detect_lang(title + " " + plain_text[:500], default_lang=default_lang)

    # Word count & reading time
    word_count = len(re.findall(r"[\w\u0600-\u06FF]+", plain_text))
    read_minutes = max(1, round(word_count / 190))

    # Extract sortable date string (best available)
    date_display = (
        meta.get("original_timestamp")
        or meta.get("publish_date")
        or meta.get("created")
        or doc_record.get("modifiedTime", "")[:10]
    )
    sort_date = compute_sort_date(
        meta.get("original_timestamp"),
        meta.get("publish_date"),
        meta.get("created"),
        doc_record.get("modifiedTime"),
    )

    youtube_id = extract_youtube_id(meta.get("source_url")) if section == "youtube" else None

    search_blob = normalize_for_search(
        " ".join(
            filter(
                None,
                [
                    title,
                    section,
                    category or "",
                    meta.get("author", ""),
                    meta.get("channel", ""),
                    translation,
                    plain_text,
                ],
            )
        )
    )

    return {
        "id": doc_record["id"],
        "title": title,
        "section": section,
        "category": resolved_category,
        "lang": lang,
        "dir": "rtl" if lang == "ar" else "ltr",
        "author": meta.get("author") or None,
        "channel": meta.get("channel") or None,
        "duration": meta.get("duration") or None,
        "publish_date": meta.get("publish_date") or None,
        "original_timestamp": meta.get("original_timestamp") or None,
        "created": meta.get("created") or None,
        "source_url": meta.get("source_url") or None,
        "youtube_id": youtube_id,
        "translation": translation or None,
        "pos": pos or None,
        "date_display": date_display,
        "sort_date": sort_date,
        "modified_time": doc_record.get("modifiedTime", ""),
        "word_count": word_count,
        "read_minutes": read_minutes,
        "excerpt": excerpt,
        "headings": headings if len(headings) >= 3 else [],
        "html": body_html,
        "search_text": search_blob,
    }


def compute_sort_date(*candidates: str | None) -> str:
    """Return an ISO-like sortable YYYY-MM-DD HH:MM string from best available date."""
    for c in candidates:
        if not c:
            continue
        s = c.strip()
        # YYYY-MM-DD ...
        m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}))?", s)
        if m:
            return f"{m.group(1)} {m.group(2) or '00:00'}"
        # "Jul 26, 2026 at 8:42 PM"
        for fmt in ("%b %d, %Y at %I:%M %p", "%B %d, %Y at %I:%M %p", "%b %d, %Y"):
            try:
                dt = datetime.strptime(s, fmt)
                return dt.strftime("%Y-%m-%d %H:%M")
            except ValueError:
                pass
    return "1970-01-01 00:00"


def parse_section_args(raw_values: list[str] | None) -> set[str]:
    """Parse comma-separated and/or repeated section name flags into a normalized set."""
    out: set[str] = set()
    if not raw_values:
        return out
    for val in raw_values:
        for part in val.split(","):
            s = part.strip().lower()
            if s:
                out.add(s)
    return out


def build_site(
    kb_dir: Path,
    site_dir: Path,
    cache_dir: Path,
    kb_folder_id: str | None = None,
    skip_sync: bool = False,
    force_export: bool = False,
    public_mode: bool = False,
    exclude_sections: set[str] | None = None,
    include_sections: set[str] | None = None,
    workers: int = 3,
    site_title: str = "Knowledge Base",
) -> dict[str, Any]:
    """Export KB from Drive (unless skip_sync) and generate static HTML site."""
    global _ACTIVE_KB_DIR
    _ACTIVE_KB_DIR = kb_dir
    manifest_path = cache_dir / "manifest.json"
    has_drive_api = _load_drive_api_creds(kb_dir) is not None
    if not skip_sync and not has_drive_api and shutil.which("gdrive") is None:
        if not force_export and manifest_path.exists():
            print(
                "Note: Neither Google Drive API token nor 'gdrive' CLI is available in this shell.\n"
                "      Using cached Google Docs from .kb_site_cache/ instead.",
                flush=True,
            )
            skip_sync = True
        else:
            raise RuntimeError(
                "Neither Google Drive API token (kb_agent/token.json) nor 'gdrive' CLI is available.\n"
                "Run `kb-agent publish` (using kb_agent/.venv) or omit --force to rebuild from .kb_site_cache/."
            )

    if not skip_sync:
        mode = "Google Drive API" if has_drive_api else "gdrive CLI"
        print(f"Discovering Google Drive kb/ folder tree via {mode}...", flush=True)
        kb_folder_id, drive_docs = discover_drive_kb(kb_folder_id, kb_dir=kb_dir)
        sync_stats = sync_docs_to_cache(
            drive_docs,
            cache_dir=cache_dir,
            force=force_export,
            workers=workers,
        )
    else:
        if not manifest_path.exists():
            raise RuntimeError(f"Cache manifest not found at {manifest_path}. Run without --skip-sync first.")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        drive_docs = list(manifest.get("docs", {}).values())
        sync_stats = {"exported": 0, "cached": len(drive_docs), "failed": []}

    known_sections = set(SECTION_ORDER) | {d["section"] for d in drive_docs}
    excluded = set(exclude_sections or ())
    included = set(include_sections or ())

    # Fail loudly on unknown section names so a typo never accidentally leaks a private section
    unknown_exc = excluded - known_sections
    unknown_inc = included - known_sections
    if unknown_exc or unknown_inc:
        bad = sorted(unknown_exc | unknown_inc)
        valid = ", ".join(sorted(known_sections))
        raise ValueError(f"Unknown section name(s): {', '.join(bad)}. Valid sections: {valid}")

    def _is_section_allowed(sec: str) -> bool:
        if included and sec not in included:
            return False
        if sec in excluded:
            return False
        return True

    docs_dir = cache_dir / "docs"
    entries: list[dict[str, Any]] = []
    missing_files = 0
    excluded_entry_count = 0

    for rec in drive_docs:
        if not _is_section_allowed(rec["section"]):
            excluded_entry_count += 1
            continue
        md_file = docs_dir / f"{rec['id']}.md"
        if not md_file.exists():
            missing_files += 1
            continue
        raw_md = md_file.read_text(encoding="utf-8")
        parsed = parse_document_markdown(raw_md, rec)
        if not public_mode:
            parsed["drive_url"] = f"https://docs.google.com/document/d/{rec['id']}/edit"
        entries.append(parsed)

    # Sort entries cleanly: section order, then newest sort_date descending, then title
    sec_rank = {s: i for i, s in enumerate(SECTION_ORDER)}
    entries.sort(
        key=lambda e: (
            sec_rank.get(e["section"], 99),
            e["title"].lower() if e["section"] in ("words_en", "words_ar") else "",
            "" if e["section"] in ("words_en", "words_ar") else e["sort_date"],
        )
    )
    # For non-vocabulary sections, sort newest first within each section
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in entries:
        grouped[e["section"]].append(e)

    ordered_entries: list[dict[str, Any]] = []
    for sec in SECTION_ORDER + [s for s in grouped if s not in SECTION_ORDER]:
        sec_list = grouped.get(sec, [])
        if sec in ("words_en", "words_ar"):
            sec_list.sort(key=lambda x: x["title"].lower())
        else:
            sec_list.sort(key=lambda x: (x["sort_date"], x["title"].lower()), reverse=True)
        ordered_entries.extend(sec_list)

    # Build section summary metadata (completely omitting excluded sections)
    sections_summary: list[dict[str, Any]] = []
    all_sections = [
        s
        for s in (list(SECTION_ORDER) + [s for s in grouped if s not in SECTION_ORDER])
        if _is_section_allowed(s)
    ]
    for sec in all_sections:
        sec_docs = grouped.get(sec, [])
        smeta = SECTION_META.get(
            sec,
            {
                "label": sec.replace("_", " ").title(),
                "label_ar": sec,
                "icon": "file",
                "categorized": any(d.get("category") for d in sec_docs),
                "default_lang": "en",
                "description": "",
            },
        )
        cat_counts = Counter(d["category"] for d in sec_docs if d.get("category"))
        categories = []
        if smeta["categorized"]:
            for c in CATEGORY_ORDER + [k for k in cat_counts if k not in CATEGORY_ORDER]:
                categories.append(
                    {
                        "id": c,
                        "label": CATEGORY_LABELS.get(c, {}).get("en", c.title()),
                        "label_ar": CATEGORY_LABELS.get(c, {}).get("ar", c),
                        "count": cat_counts.get(c, 0),
                    }
                )
        sections_summary.append(
            {
                "id": sec,
                "label": smeta["label"],
                "label_ar": smeta["label_ar"],
                "icon": smeta["icon"],
                "categorized": smeta["categorized"],
                "default_lang": smeta["default_lang"],
                "description": smeta["description"],
                "count": len(sec_docs),
                "categories": categories,
            }
        )

    payload = {
        "meta": {
            "title": site_title,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "total_entries": len(ordered_entries),
            "public_mode": public_mode,
        },
        "sections": sections_summary,
        "entries": ordered_entries,
    }

    # Write static site output
    site_dir.mkdir(parents=True, exist_ok=True)
    for asset_name in ("styles.css", "app.js"):
        shutil.copy2(ASSETS_DIR / asset_name, site_dir / asset_name)
    # Bake site_title into index.html <title> for instant browser tab & link-preview accuracy
    index_html = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")
    index_html = index_html.replace(
        "<title>Knowledge Base</title>",
        f"<title>{html.escape(site_title)}</title>",
        1,
    )
    (site_dir / "index.html").write_text(index_html, encoding="utf-8")

    # Write kb-data.js (works offline via file:// AND over HTTP)
    json_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # Escape closing script tags defensively
    json_str = json_str.replace("</script>", "<\\/script>")
    (site_dir / "kb-data.js").write_text(f"window.KB_DATA = {json_str};\n", encoding="utf-8")

    # Add .nojekyll so GitHub Pages serves cleanly without Jekyll processing
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")

    return {
        "site_dir": str(site_dir),
        "total_entries": len(ordered_entries),
        "excluded_entries": excluded_entry_count,
        "included_sections": [s["id"] for s in sections_summary],
        "excluded_sections": sorted(s for s in known_sections if not _is_section_allowed(s)),
        "missing_files": missing_files,
        "sync": sync_stats,
        "data_size_kb": round((site_dir / "kb-data.js").stat().st_size / 1024, 1),
    }


def serve_site(site_dir: Path, port: int = 8765) -> None:
    os.chdir(site_dir)
    handler = http.server.SimpleHTTPRequestHandler
    with socketserver.TCPServer(("127.0.0.1", port), handler) as httpd:
        url = f"http://127.0.0.1:{port}/"
        print(f"Serving KB viewer at {url} (Ctrl+C to stop)", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopped.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Export Google Drive KB and build static HTML viewer.")
    parser.add_argument(
        "--assets-dir",
        "--kb-dir",
        dest="kb_dir",
        type=Path,
        default=DEFAULT_KB_DIR,
        help="Path to KB assets directory",
    )
    parser.add_argument("--site-dir", type=Path, default=None, help="Output directory for static site (default: code/.local/site)")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Cache directory for exported docs (default: code/.local/cache)")
    parser.add_argument("--kb-folder-id", default=None, help="Optional Google Drive kb/ folder ID")
    parser.add_argument("--skip-sync", action="store_true", help="Rebuild HTML from existing local cache without calling Google Drive")
    parser.add_argument("--force", action="store_true", help="Re-export all docs from Google Drive ignoring cache")
    parser.add_argument("--public", action="store_true", help="Omit private Google Docs edit links (recommended before publishing publicly)")
    parser.add_argument(
        "--exclude",
        "--exclude-sections",
        dest="exclude_sections",
        action="append",
        default=[],
        metavar="SECTIONS",
        help="Exclude section(s) from the built site (comma-separated or repeated, e.g. --exclude thoughts_ar,thoughts_en)",
    )
    parser.add_argument(
        "--include",
        "--include-sections",
        dest="include_sections",
        action="append",
        default=[],
        metavar="SECTIONS",
        help="Include only these section(s) in the built site (comma-separated or repeated)",
    )
    parser.add_argument("--workers", type=int, default=3, help="Concurrent Drive export workers (default: 3)")
    parser.add_argument("--title", default=None, help="Site title displayed in the header (defaults to publish_config.json or 'Knowledge Base')")
    parser.add_argument("--serve", action="store_true", help="Start a local HTTP preview server after building")
    parser.add_argument("--port", type=int, default=8765, help="Port for --serve (default: 8765)")
    args = parser.parse_args()

    site_dir = args.site_dir or Path((os.getenv("KB_LOCAL_SITE_DIR") or "").strip() or DEFAULT_LOCAL_SITE_DIR).expanduser()
    cache_dir = args.cache_dir or Path((os.getenv("KB_CACHE_DIR") or "").strip() or DEFAULT_CACHE_DIR).expanduser()
    site_title = args.title or (os.getenv("KB_SITE_TITLE") or "").strip() or None
    if not site_title and DEFAULT_CONFIG_PATH.exists():
        try:
            cfg_data = json.loads(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
            site_title = cfg_data.get("title")
        except Exception:
            pass
    site_title = site_title or "Knowledge Base"

    try:
        result = build_site(
            kb_dir=args.kb_dir,
            site_dir=site_dir,
            cache_dir=cache_dir,
            kb_folder_id=args.kb_folder_id,
            skip_sync=args.skip_sync,
            force_export=args.force,
            public_mode=args.public,
            exclude_sections=parse_section_args(args.exclude_sections),
            include_sections=parse_section_args(args.include_sections),
            workers=args.workers,
            site_title=site_title,
        )
    except ValueError as exc:
        parser.error(str(exc))

    excl_note = (
        f"\n  Excluded: {', '.join(result['excluded_sections'])} ({result['excluded_entries']} entries omitted)"
        if result["excluded_sections"]
        else ""
    )
    print(
        f"\nBuilt static KB viewer at {result['site_dir']}/index.html\n"
        f"  Entries : {result['total_entries']}\n"
        f"  Bundle  : {result['data_size_kb']} KB\n"
        f"  Exported: {result['sync']['exported']} new/updated, {result['sync']['cached']} cached, {len(result['sync']['failed'])} failed"
        f"{excl_note}",
        flush=True,
    )

    if args.serve:
        serve_site(site_dir, port=args.port)


if __name__ == "__main__":
    main()
