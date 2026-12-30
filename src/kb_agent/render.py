"""Deterministic Markdown and Arabic RTL HTML renderers for KB documents."""

from __future__ import annotations

from datetime import datetime
import html as html_lib
import re
from typing import Any
from zoneinfo import ZoneInfo

from .models import MediaSummaryOutput, ThoughtOutput, WordOutput

_ARABIC_RE = re.compile(r"[\u0600-\u06ff]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_URL_RE = re.compile(r"https?://\S+")
_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")


def is_rtl_markdown(md: str) -> bool:
    """Return True when the document is predominantly Arabic (should render RTL in Google Docs)."""
    # Strip URLs so YouTube/article links don't skew Latin character counts
    stripped = _URL_RE.sub("", md)
    ar_count = len(_ARABIC_RE.findall(stripped))
    if ar_count < 10:
        return False
    first_heading = ""
    for line in stripped.splitlines():
        if line.startswith("# "):
            first_heading = line[2:]
            break
    if first_heading:
        return bool(_ARABIC_RE.search(first_heading))
    latin_count = len(_LATIN_RE.findall(stripped))
    return ar_count > latin_count


def _render_inline_html(text: str) -> str:
    escaped = html_lib.escape(text, quote=False)
    # Protect links and inline code with placeholders so bold/italic don't mangle URLs
    placeholders: list[str] = []

    def _stash(fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(fragment)
        return f"\x00PH{idx}\x00"

    def _link_sub(m: re.Match[str]) -> str:
        label = _BOLD_RE.sub(r"<strong>\1</strong>", m.group(1))
        href = html_lib.escape(m.group(2), quote=True)
        return _stash(f'<a href="{href}">{label}</a>')

    def _code_sub(m: re.Match[str]) -> str:
        return _stash(f'<code dir="ltr">{m.group(1)}</code>')

    escaped = _LINK_RE.sub(_link_sub, escaped)
    escaped = _CODE_RE.sub(_code_sub, escaped)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _ITALIC_RE.sub(r"<em>\1</em>", escaped)

    for idx, fragment in enumerate(placeholders):
        escaped = escaped.replace(f"\x00PH{idx}\x00", fragment)
    return escaped


def _split_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def markdown_to_rtl_html(md: str) -> str:
    """Convert our KB Markdown documents into clean RTL HTML for native Google Docs import."""
    lines = md.splitlines()
    out: list[str] = [
        "<!DOCTYPE html>",
        '<html lang="ar" dir="rtl">',
        "<head>",
        '<meta charset="utf-8">',
        "<style>",
        (
            "body { direction: rtl; text-align: right; "
            "font-family: 'Noto Naskh Arabic', 'Amiri', serif; "
            "font-size: 11.5pt; line-height: 1.65; color: #1f2937; }"
        ),
        (
            "h1.doc-title { direction: rtl; text-align: right; "
            "font-family: 'Amiri', serif; font-size: 22pt; font-weight: bold; "
            "color: #111827; margin: 0 0 14pt 0; line-height: 1.35; }"
        ),
        (
            "h1, h2, h3 { direction: rtl; text-align: right; "
            "font-family: 'Amiri', serif; font-weight: bold; color: #111827; }"
        ),
        "h1 { font-size: 16pt; margin: 18pt 0 8pt 0; }",
        "h2 { font-size: 14pt; margin: 14pt 0 6pt 0; }",
        "h3 { font-size: 12.5pt; margin: 10pt 0 4pt 0; }",
        (
            "p { direction: rtl; text-align: right; "
            "font-family: 'Noto Naskh Arabic', 'Amiri', serif; "
            "margin: 0 0 8pt 0; }"
        ),
        "ul, ol { direction: rtl; text-align: right; margin: 4pt 0 10pt 0; }",
        (
            "li { direction: rtl; text-align: right; "
            "font-family: 'Noto Naskh Arabic', 'Amiri', serif; "
            "margin-bottom: 5pt; }"
        ),
        "table { direction: rtl; border-collapse: collapse; width: 100%; margin: 10pt 0 16pt 0; }",
        (
            "th, td { direction: rtl; text-align: right; "
            "font-family: 'Noto Naskh Arabic', 'Amiri', serif; font-size: 10.5pt; "
            "border: 1px solid #d1d5db; padding: 6pt 10pt; vertical-align: top; }"
        ),
        "th { background-color: #f3f4f6; font-weight: bold; color: #111827; }",
        "a { color: #1d4ed8; text-decoration: none; }",
        "</style>",
        "</head>",
        '<body dir="rtl">',
    ]

    i = 0
    n = len(lines)
    seen_title = False
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        # Headings: map Markdown `#` -> styled doc title, `##` -> h1, `###` -> h2
        m_h = re.match(r"^(#{1,3})\s+(.*)$", stripped)
        if m_h:
            level = len(m_h.group(1))
            content_html = _render_inline_html(m_h.group(2))
            if level == 1 and not seen_title:
                seen_title = True
                out.append(f'<h1 class="doc-title" dir="rtl">{content_html}</h1>')
            elif level == 2:
                out.append(f'<h1 dir="rtl">{content_html}</h1>')
            else:
                out.append(f'<h{min(level, 3)} dir="rtl">{content_html}</h{min(level, 3)}>')
            i += 1
            continue

        # Markdown pipe table
        if (
            "|" in stripped
            and i + 1 < n
            and _TABLE_SEP_RE.match(lines[i + 1])
        ):
            headers = _split_table_row(stripped)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            out.append('<table dir="rtl">')
            out.append("<thead><tr>")
            for h in headers:
                out.append(f'<th dir="rtl">{_render_inline_html(h)}</th>')
            out.append("</tr></thead><tbody>")
            for row in rows:
                out.append("<tr>")
                for cell in row:
                    out.append(f'<td dir="rtl">{_render_inline_html(cell)}</td>')
                out.append("</tr>")
            out.append("</tbody></table>")
            continue

        # Unordered list
        if re.match(r"^[-*]\s+", stripped):
            out.append('<ul dir="rtl">')
            while i < n and re.match(r"^\s*[-*]\s+", lines[i]):
                item_text = re.sub(r"^\s*[-*]\s+", "", lines[i]).strip()
                out.append(f'<li dir="rtl">{_render_inline_html(item_text)}</li>')
                i += 1
            out.append("</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            out.append('<ol dir="rtl">')
            while i < n and re.match(r"^\s*\d+\.\s+", lines[i]):
                item_text = re.sub(r"^\s*\d+\.\s+", "", lines[i]).strip()
                out.append(f'<li dir="rtl">{_render_inline_html(item_text)}</li>')
                i += 1
            out.append("</ol>")
            continue

        # Paragraph (preserve intentional single line breaks for poetry/sayings)
        para_lines: list[str] = []
        while (
            i < n
            and lines[i].strip()
            and not re.match(r"^(#{1,3})\s+", lines[i].strip())
            and not re.match(r"^\s*[-*]\s+", lines[i])
            and not re.match(r"^\s*\d+\.\s+", lines[i])
            and not ("|" in lines[i] and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))
        ):
            para_lines.append(_render_inline_html(lines[i].rstrip()))
            i += 1
        out.append(f'<p dir="rtl">{"<br>".join(para_lines)}</p>')

    out.extend(["</body>", "</html>"])
    return "\n".join(out)


def format_created_timestamp(tz_name: str = "America/Chicago") -> str:
    return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M %Z")


def render_youtube_doc(
    fetched: dict[str, Any],
    summary: MediaSummaryOutput,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for a YouTube entry."""
    canonical_url = fetched["canonical_url"]
    publish_date = fetched.get("publish_date") or "Unknown"
    channel = fetched.get("channel") or "Unknown"
    title = summary.title.strip() or fetched.get("title") or "Untitled Video"

    if summary.language == "ar":
        lines = [
            f"# {title}",
            "",
            "| البيان | التفاصيل |",
            "| --- | --- |",
            f"| **التاريخ (تاريخ الإنشاء)** | {created_str} |",
            f"| **تاريخ نشر الفيديو** | {publish_date} |",
            f"| **المدة** | {fetched.get('duration_ar', 'غير محدد')} |",
            f"| **القناة** | {channel} |",
            f"| **رابط اليوتيوب** | [{canonical_url}]({canonical_url}) |",
            f"| **التصنيف** | {summary.category} |",
            "",
            "## نظرة عامة",
            "",
            summary.overview.strip(),
        ]
    else:
        lines = [
            f"# {title}",
            "",
            "| Metadata Field | Details |",
            "| --- | --- |",
            f"| **Created** | {created_str} |",
            f"| **Publish Date** | {publish_date} |",
            f"| **Duration** | {fetched.get('duration_en', 'Unknown')} |",
            f"| **Channel** | {channel} |",
            f"| **YouTube URL** | [{canonical_url}]({canonical_url}) |",
            f"| **Category** | `{summary.category}` |",
            "",
            "## Overview",
            "",
            summary.overview.strip(),
        ]

    for idx, sec in enumerate(summary.sections, start=1):
        lines.extend(["", f"## {idx}. {sec.heading.strip()}", ""])
        for b in sec.bullets:
            lines.append(f"- **{b.point.strip()}:** {b.detail.strip()}")

    meta = f"`{canonical_url}` ({publish_date})"
    return title, "\n".join(lines).strip() + "\n", meta


def render_pdf_doc(
    source_label: str,
    original_title: str,
    summary: MediaSummaryOutput,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for a PDF entry."""
    title = original_title.strip() or summary.title.strip()
    if summary.language == "ar":
        lines = [
            f"# {title}",
            "",
            "| البيان | التفاصيل |",
            "| --- | --- |",
            f"| **تاريخ الإنشاء** | {created_str} |",
            f"| **المصدر** | `{source_label}` |",
            f"| **المجلد** | `kb/pdfs/{summary.category}/` |",
            f"| **التصنيف** | {summary.category} |",
            "",
            "## نظرة عامة",
            "",
            summary.overview.strip(),
        ]
    else:
        lines = [
            f"# {title}",
            "",
            "| Metadata Field | Details |",
            "| --- | --- |",
            f"| **Created** | {created_str} |",
            f"| **Source** | `{source_label}` |",
            f"| **Folder** | `kb/pdfs/{summary.category}/` |",
            f"| **Category** | `{summary.category}` |",
            "",
            "## Overview",
            "",
            summary.overview.strip(),
        ]

    for idx, sec in enumerate(summary.sections, start=1):
        lines.extend(["", f"## {idx}. {sec.heading.strip()}", ""])
        for b in sec.bullets:
            lines.append(f"- **{b.point.strip()}:** {b.detail.strip()}")

    meta = f"`{source_label}`"
    return title, "\n".join(lines).strip() + "\n", meta


def render_article_doc(
    url: str,
    summary: MediaSummaryOutput,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for a web article entry."""
    title = summary.title.strip()
    if summary.language == "ar":
        lines = [
            f"# {title}",
            "",
            "| البيان | التفاصيل |",
            "| --- | --- |",
            f"| **تاريخ الإنشاء** | {created_str} |",
            f"| **الرابط** | [{url}]({url}) |",
            f"| **المجلد** | `kb/articles/{summary.category}/` |",
            f"| **التصنيف** | {summary.category} |",
            "",
            "## نظرة عامة",
            "",
            summary.overview.strip(),
        ]
    else:
        lines = [
            f"# {title}",
            "",
            "| Metadata Field | Details |",
            "| --- | --- |",
            f"| **Created** | {created_str} |",
            f"| **Source URL** | [{url}]({url}) |",
            f"| **Folder** | `kb/articles/{summary.category}/` |",
            f"| **Category** | `{summary.category}` |",
            "",
            "## Overview",
            "",
            summary.overview.strip(),
        ]

    for idx, sec in enumerate(summary.sections, start=1):
        lines.extend(["", f"## {idx}. {sec.heading.strip()}", ""])
        for b in sec.bullets:
            lines.append(f"- **{b.point.strip()}:** {b.detail.strip()}")

    meta = f"`{url}`"
    return title, "\n".join(lines).strip() + "\n", meta


def render_thought_doc(
    section: str,
    original_timestamp: str,
    thought: ThoughtOutput,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for thoughts_ar or thoughts_en."""
    source_file = f"{section}.txt"
    title = thought.title.strip()
    if section == "thoughts_ar":
        meta_line = (
            f"**تاريخ الإنشاء:** {created_str} "
            f"**التوقيت الأصلي:** {original_timestamp} "
            f"**المصدر:** `{source_file}` "
            f"**المجلد:** `kb/{section}/{thought.category}/` "
            f"**التصنيف:** `{thought.category}`"
        )
    else:
        meta_line = (
            f"**Created:** {created_str} "
            f"**Original Timestamp:** {original_timestamp} "
            f"**Source:** `{source_file}` "
            f"**Folder:** `kb/{section}/{thought.category}/` "
            f"**Category:** `{thought.category}`"
        )

    md = f"# {title}\n\n{meta_line}\n\n{thought.cleaned_text.strip()}\n"
    return title, md, original_timestamp


def render_poetry_doc(
    title: str,
    original_timestamp: str,
    verbatim_poem: str,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for poetry_ar, preserving line breaks verbatim."""
    clean_title = title.strip()
    meta_line = (
        f"**تاريخ الإنشاء:** {created_str} "
        f"**التوقيت الأصلي:** {original_timestamp} "
        f"**المصدر:** `poetry_ar.txt` "
        f"**المجلد:** `kb/poetry_ar/`"
    )
    md = f"# {clean_title}\n\n{meta_line}\n\n{verbatim_poem.strip()}\n"
    return clean_title, md, original_timestamp


def render_word_doc(
    section: str,
    word: str,
    lexical: WordOutput,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for words_en or words_ar."""
    source_file = f"{section}.txt"
    trans_label = "Arabic Translation" if section == "words_en" else "English Translation"
    pos_display = f"{lexical.part_of_speech_en.strip()} ({lexical.part_of_speech_ar.strip()})"

    lines = [
        f"# {word}",
        "",
        "| Metadata Field | Details |",
        "| --- | --- |",
        f"| **Created** | {created_str} |",
        f"| **Source** | `{source_file}` |",
        f"| **Folder** | `kb/{section}/` |",
        "",
        "## Lexical Overview",
        "",
        f"- **{trans_label}:** {lexical.translation.strip()}",
        f"- **Part of Speech:** {pos_display}",
        f"- **Definition & Nuance:** {lexical.definition_and_nuance.strip()}",
        "",
        "### Usage Examples",
        "",
    ]
    for idx, ex in enumerate(lexical.examples, start=1):
        lines.append(f"{idx}. {ex.sentence.strip()} *({ex.translation.strip()})*")

    meta = lexical.translation.strip()
    return word, "\n".join(lines).strip() + "\n", meta


def render_saying_doc(
    section: str,
    title: str,
    author: str,
    verbatim_text: str,
    created_str: str,
) -> tuple[str, str, str]:
    """Return (title, markdown, index_meta) for sayings_ar or sayings_en, preserving text verbatim."""
    source_file = f"{section}.txt"
    clean_title = title.strip()
    if section == "sayings_ar":
        meta_line = (
            f"**تاريخ الإنشاء:** {created_str} "
            f"**القائل:** {author} "
            f"**المصدر:** `{source_file}` "
            f"**المجلد:** `kb/{section}/`"
        )
    else:
        meta_line = (
            f"**Created:** {created_str} "
            f"**Author:** {author} "
            f"**Source:** `{source_file}` "
            f"**Folder:** `kb/{section}/`"
        )
    md = f"# {clean_title}\n\n{meta_line}\n\n{verbatim_text.strip()}\n"
    return clean_title, md, f"Author: {author}"


def derive_fallback_title(text: str, max_words: int = 7) -> str:
    """Deterministic title fallback from the first non-empty line."""
    for raw in text.splitlines():
        line = raw.strip().strip("-•*\"'«»")
        if line:
            words = line.split()
            title = " ".join(words[:max_words])
            return title.rstrip("،.,:;!؟?")
    return "Untitled"
