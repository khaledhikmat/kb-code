"""Tests for deterministic Markdown template rendering."""

from __future__ import annotations

from kb_agent.models import (
    MediaSummaryOutput,
    SummaryBullet,
    SummarySection,
    ThoughtOutput,
    UsageExample,
    WordOutput,
)
from kb_agent.render import (
    derive_fallback_title,
    is_rtl_markdown,
    markdown_to_rtl_html,
    render_poetry_doc,
    render_saying_doc,
    render_thought_doc,
    render_word_doc,
    render_youtube_doc,
)


def test_render_youtube_arabic_template():
    fetched = {
        "canonical_url": "https://www.youtube.com/watch?v=xyz123",
        "publish_date": "2026-08-10",
        "channel": "قناة تاريخية",
        "duration_ar": "15 دقيقة",
        "title": "عنوان أصلي",
    }
    summary = MediaSummaryOutput(
        category="history",
        title="ملخص تاريخي مهم",
        language="ar",
        overview="نظرة عامة مركزة حول موضوع الفيديو.",
        sections=[
            SummarySection(
                heading="المحور الأول",
                bullets=[SummaryBullet(point="فكرة رئيسية", detail="شرح تفصيلي للفكرة.")],
            )
        ],
    )
    title, md, meta = render_youtube_doc(fetched, summary, "2026-12-28 14:00 CST")
    assert title == "ملخص تاريخي مهم"
    assert md.startswith("# ملخص تاريخي مهم\n")
    assert "| البيان | التفاصيل |" in md
    assert "## نظرة عامة" in md
    assert "## 1. المحور الأول" in md
    assert meta == "`https://www.youtube.com/watch?v=xyz123` (2026-08-10)"


def test_render_poetry_and_saying_verbatim():
    poem = "البيت الأول\nالبيت الثاني\n\nالمقطع الثاني\nالسطر الأخير"
    title, md, meta = render_poetry_doc("قصيدة مختارة", "Aug 15, 2026 at 10:12 AM", poem, "2026-12-28 14:00 CST")
    assert title == "قصيدة مختارة"
    assert poem in md
    assert meta == "Aug 15, 2026 at 10:12 AM"

    saying = "Line one.\n\nLine two."
    s_title, s_md, s_meta = render_saying_doc(
        "sayings_en", "Short Saying", "Seneca", saying, "2026-12-28 14:00 CST"
    )
    assert s_title == "Short Saying"
    assert saying in s_md
    assert s_meta == "Author: Seneca"


def test_render_word_en_card():
    lexical = WordOutput(
        translation="سريع الزوال / عابر",
        part_of_speech_en="Adjective",
        part_of_speech_ar="صفة",
        definition_and_nuance="Lasting for a very short time.",
        examples=[
            UsageExample(sentence="Fame is ephemeral.", translation="الشهرة عابرة."),
            UsageExample(sentence="Ephemeral trends fade fast.", translation="الصيحات العابرة تتلاشى سريعاً."),
        ],
    )
    title, md, meta = render_word_doc("words_en", "Ephemeral", lexical, "2026-12-28 14:00 CST")
    assert title == "Ephemeral"
    assert "**Arabic Translation:** سريع الزوال / عابر" in md
    assert "1. Fame is ephemeral. *(الشهرة عابرة.)*" in md
    assert meta == "سريع الزوال / عابر"


def test_render_thought_and_fallback_title():
    thought = ThoughtOutput(
        category="concepts",
        title="قيمة الوقت",
        cleaned_text="الوقت أثمن ما يملك الإنسان.",
    )
    title, md, meta = render_thought_doc(
        "thoughts_ar", "Aug 15, 2026 at 10:12 AM", thought, "2026-12-28 14:00 CST"
    )
    assert title == "قيمة الوقت"
    assert "kb/thoughts_ar/concepts/" in md
    assert meta == "Aug 15, 2026 at 10:12 AM"
    assert derive_fallback_title("  \n- First line of a poem here, with punctuation.\nSecond line") == "First line of a poem here, with"


def test_rtl_detection_and_html_conversion():
    ar_md = (
        "# عنوان عربي\n\n"
        "| البيان | التفاصيل |\n"
        "| --- | --- |\n"
        "| **القناة** | عمران |\n\n"
        "## نظرة عامة\n\n"
        "السطر الأول\nالسطر الثاني\n\n"
        "- **نقطة:** شرح تفصيلي مع [رابط](https://example.com)\n"
    )
    en_md = "# Ephemeral\n\n- **Arabic Translation:** عابر\n- **Definition:** Short-lived.\n"
    idx_md = "# **Knowledge Base Index (`kb`)**\n\n* [عنوان عربي طويل جداً مع كلمات عربية كثيرة](https://docs.google.com/document/d/1/edit)\n"
    assert is_rtl_markdown(ar_md) is True
    assert is_rtl_markdown(en_md) is False
    assert is_rtl_markdown(idx_md) is False

    html_out = markdown_to_rtl_html(ar_md)
    assert '<html lang="ar" dir="rtl">' in html_out
    assert "Amiri" in html_out
    assert "Noto Naskh Arabic" in html_out
    assert '<h1 class="doc-title" dir="rtl">عنوان عربي</h1>' in html_out
    assert '<table dir="rtl">' in html_out
    assert '<p dir="rtl">السطر الأول<br>السطر الثاني</p>' in html_out
    assert '<a href="https://example.com">رابط</a>' in html_out
