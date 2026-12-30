"""Tests for safe kb/index updates and doc-ID preservation."""

from __future__ import annotations

from kb_agent.index import extract_doc_ids, insert_entries_into_index
from kb_agent.models import IndexEntry

SAMPLE_INDEX = """# Knowledge Base Index

**Last Updated:** 2026-12-20 10:00 CST **Total Entries:** 2

## 4. Thoughts - Arabic (`kb/thoughts_ar/`)

### Concepts (`kb/thoughts_ar/concepts/`)

- [فكرة قديمة](https://docs.google.com/document/d/DOC_THOUGHT_1/edit) — Aug 1, 2026 at 8:00 AM

## 6. Words - English to Arabic (`kb/words_en/`)

- [Zenith](https://docs.google.com/document/d/DOC_WORD_Z/edit) — ذروة
"""


def test_insert_preserves_existing_sorts_words_and_creates_new_subcategory():
    entries = [
        IndexEntry(
            section="words_en",
            category=None,
            title="Alacrity",
            doc_id="DOC_WORD_A",
            meta="حماس / سرعة استجابة",
        ),
        IndexEntry(
            section="thoughts_ar",
            category="strategy",
            title="خطة استراتيجية",
            doc_id="DOC_THOUGHT_2",
            meta="Aug 20, 2026 at 9:00 AM",
        ),
        IndexEntry(
            section="poetry_ar",
            category=None,
            title="قصيدة جديدة",
            doc_id="DOC_POEM_1",
            meta="Aug 21, 2026 at 7:00 PM",
        ),
    ]

    updated, added = insert_entries_into_index(SAMPLE_INDEX, entries)
    assert added == 3
    assert extract_doc_ids(updated) == {
        "DOC_THOUGHT_1",
        "DOC_WORD_Z",
        "DOC_WORD_A",
        "DOC_THOUGHT_2",
        "DOC_POEM_1",
    }
    assert "**Total Entries:** 5" in updated
    assert "### Strategy (`kb/thoughts_ar/strategy/`)" in updated
    assert "## 4c. Poetry - Arabic (`kb/poetry_ar/`)" in updated
    # Alphabetical ordering in words_en: Alacrity before Zenith
    assert updated.index("DOC_WORD_A") < updated.index("DOC_WORD_Z")

    # Idempotent second pass adds 0
    updated2, added2 = insert_entries_into_index(updated, entries)
    assert added2 == 0
    assert updated2 == updated


def test_insert_supports_drive_api_asterisk_bullets():
    drive_api_index = (
        "# **Knowledge Base Index (`kb`)**\n\n"
        "**Last Updated:** 2026-12-27 21:11 CST**Total Entries:** 1\n\n"
        "## **6\\. Words - English to Arabic (**`kb/words_en/`**)**\n\n"
        "* [Zenith](https://docs.google.com/document/d/DOC_WORD_Z/edit) — ذروة  \n"
    )
    entries = [
        IndexEntry(
            section="words_en",
            category=None,
            title="Alacrity",
            doc_id="DOC_WORD_A",
            meta="حماس",
        )
    ]
    updated, added = insert_entries_into_index(drive_api_index, entries)
    assert added == 1
    assert extract_doc_ids(updated) == {"DOC_WORD_Z", "DOC_WORD_A"}
    assert "* [Alacrity](" in updated
    assert updated.index("DOC_WORD_A") < updated.index("DOC_WORD_Z")
    assert "**Total Entries:** 2" in updated
