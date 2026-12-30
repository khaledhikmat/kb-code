"""Tests for deterministic parsers and diff engine."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from kb_agent.diff import compute_diff, count_diff_totals, match_timestamped
from kb_agent.parser import (
    canonicalize_timestamp,
    canonicalize_url,
    extract_youtube_id,
    parse_sayings_file,
    parse_timestamped_file,
)


class FakeDriveBackend:
    backend_name = "fake"

    def __init__(self, index_md: str, docs_by_section: dict[str, list[dict[str, Any]]]) -> None:
        self.index_md = index_md
        self.docs_by_section = docs_by_section

    def discover_kb_tree(self, kb_folder_id: str | None = None):
        return (
            kb_folder_id or "FOLDER_KB",
            "DOC_INDEX",
            self.docs_by_section,
            {"kb": kb_folder_id or "FOLDER_KB"},
        )

    def ensure_folder(self, kb_folder_id, rel_parts, folder_cache):
        return f"FOLDER_{'_'.join(rel_parts)}"

    def pull_doc_markdown(self, doc_id: str) -> str:
        return self.index_md

    def create_doc_from_markdown(self, title: str, markdown: str, folder_id: str) -> str:
        return "DOC_NEW"

    def update_doc_markdown(self, doc_id: str, markdown: str) -> None:
        self.index_md = markdown


def test_url_and_youtube_normalization():
    assert extract_youtube_id("https://youtu.be/abc123XYZ?si=foo") == "abc123XYZ"
    assert (
        extract_youtube_id("https://www.youtube.com/watch?v=abc123XYZ&list=PL123&index=2")
        == "abc123XYZ"
    )
    assert extract_youtube_id("https://www.youtube.com/shorts/short99") == "short99"
    assert (
        canonicalize_url("https://Example.com/post/?utm_source=x&b=2&a=1&fbclid=zzz")
        == "https://example.com/post?a=1&b=2"
    )


def test_parse_timestamped_with_narrow_nbsp_and_bidi(tmp_path: Path):
    f = tmp_path / "thoughts_ar.txt"
    f.write_text(
        "\u200fAug 15, 2026 at 10:12\u202fAM\nفكرة أولى\n\nسطر ثانٍ\n"
        "Aug 16, 2026 at 9:05 PM\nفكرة ثانية\n"
        "2026-12-29 21:35\nفكرة ثالثة بالتنسيق الجديد\n",
        encoding="utf-8",
    )
    entries = parse_timestamped_file(f)
    assert len(entries) == 3
    assert entries[0]["timestamp"] == "Aug 15, 2026 at 10:12 AM"
    assert "فكرة أولى\n\nسطر ثانٍ" == entries[0]["text"]
    assert entries[1]["timestamp"] == "Aug 16, 2026 at 9:05 PM"
    assert entries[2]["timestamp"] == "2026-12-29 21:35"
    assert entries[2]["text"] == "فكرة ثالثة بالتنسيق الجديد"


def test_timestamp_canonicalization_cross_matches_old_and_iso_formats():
    assert canonicalize_timestamp("Jul 26, 2026 at 4:34 PM") == "2026-07-26 16:34"
    assert canonicalize_timestamp("2026-07-26 16:34") == "2026-07-26 16:34"

    local_entries = [
        {"timestamp": "2026-07-26 16:34", "text": "فكرة قديمة", "hash": "h1"},
        {"timestamp": "2026-12-29 21:35", "text": "فكرة جديدة", "hash": "h2"},
    ]
    index_entries = [
        {"title": "فكرة قديمة", "doc_id": "DOC_OLD", "timestamp": "Jul 26, 2026 at 4:34 PM"},
    ]
    matched, new_items, _ = match_timestamped(local_entries, index_entries, {})
    assert len(matched) == 1
    assert matched[0]["doc_id"] == "DOC_OLD"
    assert len(new_items) == 1
    assert new_items[0]["timestamp"] == "2026-12-29 21:35"


def test_parse_sayings_preserves_stanzas(tmp_path: Path):
    f = tmp_path / "sayings_ar.txt"
    f.write_text(
        "Author: الإمام الشافعي\n\nالسطر الأول\n\nالسطر الثاني\n====\nحكمة بلا مؤلف\n=====\n",
        encoding="utf-8",
    )
    entries = parse_sayings_file(f)
    assert len(entries) == 2
    assert entries[0]["author"] == "الإمام الشافعي"
    assert entries[0]["text"] == "السطر الأول\n\nالسطر الثاني"
    assert entries[1]["author"] == "Unknown"
    assert entries[1]["text"] == "حكمة بلا مؤلف"


def test_compute_diff_separates_indexed_unindexed_new_and_review(tmp_path: Path):
    (tmp_path / "words_en.txt").write_text(
        "Ephemeral\nSerendipity\nPerspicacious\nNew Words\nUntitled\n",
        encoding="utf-8",
    )
    (tmp_path / "pdf-files.txt").write_text("missing.pdf\n", encoding="utf-8")

    index_md = (
        "# Knowledge Base Index\n\n"
        "**Last Updated:** 2026-12-27 21:11 CST **Total Entries:** 1\n\n"
        "## 6. Words - English to Arabic (`kb/words_en/`)\n\n"
        "- [Ephemeral](https://docs.google.com/document/d/DOC_EPH/edit) — عابر\n"
    )
    drive_docs = {
        "words_en": [
            {"id": "DOC_EPH", "name": "Ephemeral", "category": None, "url": "https://docs.google.com/document/d/DOC_EPH/edit"},
            {"id": "DOC_SER", "name": "Serendipity", "category": None, "url": "https://docs.google.com/document/d/DOC_SER/edit"},
        ]
    }
    report = compute_diff(tmp_path, FakeDriveBackend(index_md, drive_docs))
    total_new, total_unindexed, total_review, total_indexed = count_diff_totals(report)

    assert total_indexed == 1
    assert total_unindexed == 1
    assert total_new == 1
    assert total_review == 3  # New Words, Untitled, missing.pdf
    assert report["sections"]["words_en"]["new"] == [{"word": "Perspicacious"}]
    assert len(report["sections"]["words_en"]["in_drive_unindexed"]) == 1
