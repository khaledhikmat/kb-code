"""Deterministic async pipeline orchestrating diff -> fetch -> AI workers -> Drive -> kb/index."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .config import Settings
from .diff import compute_diff, count_diff_totals
from .drive import DriveBackend
from .fetch import fetch_article_async, fetch_pdf_async, fetch_youtube_async
from .index import insert_entries_into_index, unified_diff_preview, update_state_file
from .models import (
    CATEGORIZED_SECTIONS,
    CreatedDoc,
    IndexEntry,
    SyncFailure,
    SyncResult,
    TokenUsage,
)
from .render import (
    derive_fallback_title,
    format_created_timestamp,
    render_article_doc,
    render_pdf_doc,
    render_poetry_doc,
    render_saying_doc,
    render_thought_doc,
    render_word_doc,
    render_youtube_doc,
)
from .workers import ContentWorker

logger = logging.getLogger("kb_agent.pipeline")


async def _prepare_entry(
    section: str,
    item: dict[str, Any],
    *,
    settings: Settings,
    worker: ContentWorker,
    created_str: str,
    use_ai_titles: bool,
) -> tuple[str | None, str, str, str, str | None, bool, TokenUsage]:
    """Return (category, title, markdown, index_meta, item_hash, used_ai, usage)."""
    if section == "youtube":
        fetched = await fetch_youtube_async(item["url"])
        summary, usage = await worker.summarize_youtube(fetched)
        title, md, meta = render_youtube_doc(fetched, summary, created_str)
        return summary.category, title, md, meta, None, True, usage

    if section == "pdfs":
        if item.get("is_url"):
            # Fallback to article-style web worker if PDF is a remote URL
            fetched_art = await fetch_article_async(item["entry"])
            summary, usage = await worker.summarize_article(fetched_art)
            title, md, meta = render_pdf_doc(
                item["entry"], item.get("title_guess") or summary.title, summary, created_str
            )
            return summary.category, title, md, meta, None, True, usage
        fetched = await fetch_pdf_async(item["entry"], settings.kb_dir)
        summary, usage = await worker.summarize_pdf(fetched)
        title, md, meta = render_pdf_doc(
            fetched["filename"], fetched["title_guess"], summary, created_str
        )
        return summary.category, title, md, meta, None, True, usage

    if section == "articles":
        fetched = await fetch_article_async(item["url"])
        summary, usage = await worker.summarize_article(fetched)
        title, md, meta = render_article_doc(item["url"], summary, created_str)
        return summary.category, title, md, meta, None, True, usage

    if section in ("thoughts_ar", "thoughts_en"):
        thought, usage = await worker.process_thought(section, item["text"])
        title, md, meta = render_thought_doc(section, item["timestamp"], thought, created_str)
        return thought.category, title, md, meta, item.get("hash"), True, usage

    if section in ("words_ar", "words_en"):
        word = item["word"]
        lexical, usage = await worker.define_word(section, word)
        title, md, meta = render_word_doc(section, word, lexical, created_str)
        return None, title, md, meta, None, True, usage

    if section == "poetry_ar":
        if use_ai_titles:
            t_out, usage = await worker.generate_title(section, item["text"])
            raw_title = t_out.title
            used_ai = True
        else:
            raw_title = derive_fallback_title(item["text"])
            usage = TokenUsage()
            used_ai = False
        title, md, meta = render_poetry_doc(
            raw_title, item["timestamp"], item["text"], created_str
        )
        return None, title, md, meta, item.get("hash"), used_ai, usage

    if section in ("sayings_ar", "sayings_en"):
        if use_ai_titles:
            t_out, usage = await worker.generate_title(section, item["text"])
            raw_title = t_out.title
            used_ai = True
        else:
            raw_title = derive_fallback_title(item["text"])
            usage = TokenUsage()
            used_ai = False
        title, md, meta = render_saying_doc(
            section, raw_title, item["author"], item["text"], created_str
        )
        return None, title, md, meta, item.get("hash"), used_ai, usage

    raise ValueError(f"Unsupported section: {section}")


def _item_label(section: str, item: dict[str, Any]) -> str:
    return str(
        item.get("word")
        or item.get("url")
        or item.get("entry")
        or item.get("timestamp")
        or item.get("preview")
        or section
    )


async def run_sync(
    *,
    settings: Settings,
    drive: DriveBackend,
    worker: ContentWorker,
    dry_run: bool = False,
    backfill_unindexed: bool = False,
    use_ai_titles: bool = True,
) -> SyncResult:
    """Execute the deterministic KB sync pipeline."""
    diff_report = await asyncio.to_thread(
        compute_diff, settings.kb_dir, drive, settings.kb_folder_id
    )
    kb_folder_id: str = diff_report["kb_folder_id"]
    index_doc_id: str = diff_report["index_doc_id"]
    index_url: str = diff_report["index_url"]
    folder_cache: dict[str, str] = dict(diff_report["folder_ids"])
    orig_index_md: str = diff_report["index_markdown"]

    total_new, total_unindexed, _, total_indexed = count_diff_totals(diff_report)
    flagged_review: list[dict[str, Any]] = []
    for sec, data in diff_report["sections"].items():
        for rev in data.get("needs_review", []):
            flagged_review.append({"section": sec, **rev})

    unindexed_docs = list(diff_report["index_health"].get("unindexed_drive_docs", []))

    result = SyncResult(
        kb_dir=str(settings.kb_dir),
        index_doc_id=index_doc_id,
        index_url=index_url,
        dry_run=dry_run,
        skipped_indexed=total_indexed,
        flagged_review=flagged_review,
        unindexed_in_drive=unindexed_docs,
    )

    if total_new == 0 and not (backfill_unindexed and unindexed_docs):
        return result

    created_str = format_created_timestamp(settings.timezone)
    sem = asyncio.Semaphore(max(1, settings.concurrency))
    drive_lock = asyncio.Lock()

    work_items: list[tuple[str, dict[str, Any]]] = []
    for sec, data in diff_report["sections"].items():
        for item in data.get("new", []):
            work_items.append((sec, item))

    async def process_one(section: str, item: dict[str, Any]) -> None:
        label = _item_label(section, item)
        async with sem:
            try:
                (
                    category,
                    title,
                    markdown,
                    meta,
                    item_hash,
                    used_ai,
                    usage,
                ) = await _prepare_entry(
                    section,
                    item,
                    settings=settings,
                    worker=worker,
                    created_str=created_str,
                    use_ai_titles=use_ai_titles,
                )

                if section in CATEGORIZED_SECTIONS and not category:
                    category = "general"
                if section not in CATEGORIZED_SECTIONS:
                    category = None

                if dry_run:
                    doc_id = f"DRY_RUN_{section}_{abs(hash(title)) % 100000}"
                else:
                    rel_parts = (section, category) if category else (section,)
                    async with drive_lock:
                        folder_id = await asyncio.to_thread(
                            drive.ensure_folder, kb_folder_id, rel_parts, folder_cache
                        )
                        doc_id = await asyncio.to_thread(
                            drive.create_doc_from_markdown, title, markdown, folder_id
                        )

                created_doc = CreatedDoc(
                    section=section,
                    category=category,
                    title=title,
                    doc_id=doc_id,
                    url=f"https://docs.google.com/document/d/{doc_id}/edit",
                    meta=meta,
                    hash=item_hash,
                    used_ai=used_ai,
                    usage=usage,
                )
                result.created.append(created_doc)
                result.total_usage.add(usage)
            except Exception as exc:
                logger.exception("Failed processing %s (%s)", section, label)
                result.failures.append(
                    SyncFailure(section=section, label=label, error=str(exc))
                )

    await asyncio.gather(*(process_one(sec, item) for sec, item in work_items))

    entries_to_index: list[IndexEntry] = [
        IndexEntry(
            section=doc.section,
            category=doc.category,
            title=doc.title,
            doc_id=doc.doc_id,
            meta=doc.meta,
            hash=doc.hash,
        )
        for doc in result.created
    ]

    if backfill_unindexed:
        for udoc in unindexed_docs:
            entry = IndexEntry(
                section=udoc["section"],
                category=udoc.get("category"),
                title=udoc["name"],
                doc_id=udoc["doc_id"],
                meta="",
            )
            entries_to_index.append(entry)
            result.backfilled.append(entry)

    if entries_to_index:
        updated_md, added_count = insert_entries_into_index(
            orig_index_md, entries_to_index, tz_name=settings.timezone
        )
        if added_count > 0:
            result.index_diff = unified_diff_preview(orig_index_md, updated_md)
            if not dry_run:
                await asyncio.to_thread(drive.update_doc_markdown, index_doc_id, updated_md)
                await asyncio.to_thread(
                    update_state_file,
                    settings.kb_dir,
                    kb_folder_id,
                    index_doc_id,
                    entries_to_index,
                )

    return result
