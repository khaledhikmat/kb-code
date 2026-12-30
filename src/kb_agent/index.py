"""Safe kb/index Markdown updater and .kb_sync_state.json persistence."""

from __future__ import annotations

import difflib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .config import STATE_FILENAME
from .models import IndexEntry

DOC_BULLET_RE = re.compile(
    r"^\s*[-*]\s+\[.+?\]\(https://docs\.google\.com/document/d/([a-zA-Z0-9_-]+)"
)
SECTION_HEADER_RE = re.compile(r"^(#{1,3})\s+.*`kb/([a-z_]+)(?:/([a-z_]+))?/`")

SECTION_TITLES = {
    "youtube": "# 1. YouTube (`kb/youtube/`)",
    "pdfs": "## 2. PDFs (`kb/pdfs/`)",
    "articles": "## 3. Articles (`kb/articles/`)",
    "thoughts_ar": "## 4. Thoughts - Arabic (`kb/thoughts_ar/`)",
    "thoughts_en": "## 4b. Thoughts - English (`kb/thoughts_en/`)",
    "poetry_ar": "## 4c. Poetry - Arabic (`kb/poetry_ar/`)",
    "words_ar": "## 5. Words - Arabic to English (`kb/words_ar/`)",
    "words_en": "## 6. Words - English to Arabic (`kb/words_en/`)",
    "sayings_ar": "## 7. Sayings - Arabic (`kb/sayings_ar/`)",
    "sayings_en": "## 8. Sayings - English (`kb/sayings_en/`)",
}

CATEGORY_TITLES = {
    "concepts": "Concepts",
    "strategy": "Strategy",
    "history": "History",
    "general": "General",
}


def escape_md_label(text: str) -> str:
    return text.replace("[", r"\[").replace("]", r"\]").replace("_", r"\_")


def format_bullet(entry: IndexEntry, bullet_char: str = "-") -> str:
    title = escape_md_label(entry.title)
    meta = entry.meta.strip()
    if meta:
        return f"{bullet_char} [{title}]({entry.url}) — {meta}"
    return f"{bullet_char} [{title}]({entry.url})"


def extract_doc_ids(md: str) -> set[str]:
    ids: set[str] = set()
    for line in md.splitlines():
        m = DOC_BULLET_RE.match(line)
        if m:
            ids.add(m.group(1))
    return ids


def insert_entries_into_index(
    md: str,
    new_entries: list[IndexEntry],
    tz_name: str = "America/Chicago",
) -> tuple[str, int]:
    """Append new entries into kb/index markdown without ever dropping an existing doc ID."""
    existing_ids = extract_doc_ids(md)
    to_add = [e for e in new_entries if e.doc_id not in existing_ids]
    if not to_add:
        return md, 0

    lines = md.splitlines()
    # Match the existing document's bullet style ('*' for Drive API export, '-' for gdocs pull)
    star_bullets = sum(1 for ln in lines if ln.lstrip().startswith("* ["))
    dash_bullets = sum(1 for ln in lines if ln.lstrip().startswith("- ["))
    bullet_char = "*" if star_bullets > dash_bullets else "-"
    added_count = 0

    for entry in to_add:
        section = entry.section
        category = entry.category
        bullet = format_bullet(entry, bullet_char=bullet_char)

        target_idx = None
        section_idx = None
        for i, line in enumerate(lines):
            m = SECTION_HEADER_RE.match(line)
            if not m:
                continue
            sec_name, cat_name = m.group(2), m.group(3)
            if sec_name == section and cat_name is None:
                section_idx = i
            if sec_name == section and cat_name == category:
                target_idx = i
                break

        if section_idx is None and target_idx is None:
            sec_header = SECTION_TITLES.get(section, f"## {section} (`kb/{section}/`)")
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(sec_header)
            lines.append("")
            section_idx = len(lines) - 2
            if category is None:
                target_idx = section_idx

        if target_idx is None and category is not None and section_idx is not None:
            insert_at = len(lines)
            for j in range(section_idx + 1, len(lines)):
                if re.match(r"^#{1,2}\s+", lines[j]):
                    insert_at = j
                    break
            if section_idx + 2 < insert_at and "No entries yet" in lines[section_idx + 2]:
                del lines[section_idx + 2]
                insert_at -= 1
            cat_label = CATEGORY_TITLES.get(category, category.title())
            sub_header = f"### {cat_label} (`kb/{section}/{category}/`)"
            block = [sub_header, "", bullet, ""]
            lines[insert_at:insert_at] = block
            added_count += 1
            continue

        assert target_idx is not None
        end_idx = len(lines)
        for j in range(target_idx + 1, len(lines)):
            if lines[j].startswith("#"):
                end_idx = j
                break

        for j in range(target_idx + 1, end_idx):
            if "No entries yet" in lines[j]:
                del lines[j]
                end_idx -= 1
                break

        if section in ("words_ar", "words_en"):
            bullet_start = target_idx + 1
            while bullet_start < end_idx and not lines[bullet_start].strip():
                bullet_start += 1
            insert_pos = end_idx
            while insert_pos > bullet_start and not lines[insert_pos - 1].strip():
                insert_pos -= 1
            target_key = entry.title.lower()
            for j in range(bullet_start, insert_pos):
                m_lbl = re.match(r"^\s*[-*]\s+\[(.+?)\]\(", lines[j])
                if m_lbl:
                    existing_lbl = re.sub(
                        r"\\([\\`*_{}\[\]()#+\-.!|])", r"\1", m_lbl.group(1)
                    ).lower()
                    if target_key < existing_lbl:
                        insert_pos = j
                        break
        else:
            insert_pos = end_idx
            while insert_pos > target_idx + 1 and not lines[insert_pos - 1].strip():
                insert_pos -= 1

        lines.insert(insert_pos, bullet)
        added_count += 1

    updated = "\n".join(lines) + "\n"

    new_ids = extract_doc_ids(updated)
    dropped = existing_ids - new_ids
    if dropped:
        raise RuntimeError(
            f"Safety check failed: {len(dropped)} existing doc IDs would be dropped!"
        )

    now_str = datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M %Z")
    updated = re.sub(
        r"(\*\*Last Updated:\*\*\s*)([^\*\r\n\v]+)",
        rf"\g<1>{now_str}",
        updated,
        count=1,
    )
    updated = re.sub(
        r"(\*\*Total Entries:\*\*\s*)\d+",
        rf"\g<1>{len(new_ids)}",
        updated,
        count=1,
    )
    return updated, added_count


def unified_diff_preview(orig_md: str, updated_md: str) -> str:
    return "\n".join(
        difflib.unified_diff(
            orig_md.splitlines(),
            updated_md.splitlines(),
            fromfile="kb/index (before)",
            tofile="kb/index (after)",
            lineterm="",
        )
    )


def load_state(kb_dir: Path) -> dict[str, Any]:
    state_path = kb_dir / STATE_FILENAME
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def update_state_file(
    kb_dir: Path,
    kb_folder_id: str | None,
    index_doc_id: str,
    new_entries: list[IndexEntry],
) -> Path:
    state_path = kb_dir / STATE_FILENAME
    state = load_state(kb_dir)
    if kb_folder_id:
        state["kb_folder_id"] = kb_folder_id
    state["index_doc_id"] = index_doc_id
    entries_map = state.setdefault("entries", {})
    for entry in new_entries:
        if entry.hash:
            entries_map[entry.hash] = {
                "doc_id": entry.doc_id,
                "section": entry.section,
                "category": entry.category,
                "title": entry.title,
            }
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return state_path
