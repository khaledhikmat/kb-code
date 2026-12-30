"""End-to-end async pipeline tests with fake Drive backend & fake AI worker, plus SDK config verification."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kb_agent.config import Settings
from kb_agent.models import (
    MediaSummaryOutput,
    SummaryBullet,
    SummarySection,
    ThoughtOutput,
    TitleOutput,
    TokenUsage,
    UsageExample,
    WordOutput,
)
from kb_agent.pipeline import run_sync
from kb_agent.workers import AntigravityWorker


class InMemoryDriveBackend:
    backend_name = "memory"

    def __init__(self, index_md: str, docs_by_section: dict[str, list[dict[str, Any]]]) -> None:
        self.index_md = index_md
        self.docs_by_section = {k: list(v) for k, v in docs_by_section.items()}
        self.created_docs: list[dict[str, Any]] = []
        self.created_folders: list[tuple[str, ...]] = []
        self._counter = 1

    def discover_kb_tree(self, kb_folder_id: str | None = None):
        return (
            kb_folder_id or "KB_ROOT",
            "INDEX_ID",
            {k: list(v) for k, v in self.docs_by_section.items()},
            {"kb": kb_folder_id or "KB_ROOT"},
        )

    def ensure_folder(self, kb_folder_id, rel_parts, folder_cache):
        key = "kb/" + "/".join(rel_parts)
        if key not in folder_cache:
            self.created_folders.append(rel_parts)
            folder_cache[key] = f"FID_{'_'.join(rel_parts)}"
        return folder_cache[key]

    def pull_doc_markdown(self, doc_id: str) -> str:
        return self.index_md

    def create_doc_from_markdown(self, title: str, markdown: str, folder_id: str) -> str:
        doc_id = f"NEW_DOC_{self._counter}"
        self._counter += 1
        self.created_docs.append(
            {"id": doc_id, "title": title, "markdown": markdown, "folder_id": folder_id}
        )
        # Also reflect in Drive tree for idempotency check
        section = folder_id.replace("FID_", "").split("_")[0]
        if folder_id.startswith("FID_words_en"):
            section = "words_en"
        elif folder_id.startswith("FID_thoughts_ar"):
            section = "thoughts_ar"
        elif folder_id.startswith("FID_poetry_ar"):
            section = "poetry_ar"
        self.docs_by_section.setdefault(section, []).append(
            {
                "id": doc_id,
                "name": title,
                "category": None,
                "url": f"https://docs.google.com/document/d/{doc_id}/edit",
            }
        )
        return doc_id

    def update_doc_markdown(self, doc_id: str, markdown: str) -> None:
        self.index_md = markdown


class FakeWorker:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def summarize_youtube(self, fetched):
        self.calls.append("youtube")
        return (
            MediaSummaryOutput(
                category="concepts",
                title="YT Summary",
                language="en",
                overview="Overview text.",
                sections=[SummarySection(heading="Main", bullets=[SummaryBullet(point="P", detail="D")])],
            ),
            TokenUsage(prompt_tokens=100, candidate_tokens=50, total_tokens=150),
        )

    async def summarize_pdf(self, fetched):
        self.calls.append("pdf")
        return await self.summarize_youtube(fetched)

    async def summarize_article(self, fetched):
        self.calls.append("article")
        return await self.summarize_youtube(fetched)

    async def process_thought(self, section, text):
        self.calls.append(f"thought:{section}")
        return (
            ThoughtOutput(category="concepts", title="تأمل في المعرفة", cleaned_text=text),
            TokenUsage(prompt_tokens=40, candidate_tokens=30, total_tokens=70),
        )

    async def define_word(self, section, word):
        self.calls.append(f"word:{word}")
        return (
            WordOutput(
                translation="بصيرة نافذة",
                part_of_speech_en="Adjective",
                part_of_speech_ar="صفة",
                definition_and_nuance="Having a ready insight into things.",
                examples=[
                    UsageExample(sentence="A perspicacious remark.", translation="ملاحظة ثاقبة."),
                    UsageExample(sentence="She is perspicacious.", translation="إنها نافذة البصيرة."),
                ],
            ),
            TokenUsage(prompt_tokens=30, candidate_tokens=60, total_tokens=90),
        )

    async def generate_title(self, section, text):
        self.calls.append(f"title:{section}")
        return TitleOutput(title="Generated Title"), TokenUsage(total_tokens=20)


@pytest.mark.asyncio
async def test_pipeline_dry_run_then_live_and_idempotent(tmp_path: Path):
    (tmp_path / "words_en.txt").write_text("Perspicacious\nNew Words\n", encoding="utf-8")
    (tmp_path / "thoughts_ar.txt").write_text(
        "Dec 28, 2026 at 1:00 PM\nالمعرفة تراكمية وتحتاج إلى صبر.\n",
        encoding="utf-8",
    )
    (tmp_path / "poetry_ar.txt").write_text(
        "Dec 28, 2026 at 1:15 PM\nعلى قدر أهل العزم تأتي العزائم\nوتأتي على قدر الكرام المكارم\n",
        encoding="utf-8",
    )

    initial_index = (
        "# Knowledge Base Index\n\n"
        "**Last Updated:** 2026-12-27 21:11 CST **Total Entries:** 0\n\n"
        "## 4. Thoughts - Arabic (`kb/thoughts_ar/`)\n\n"
        "## 6. Words - English to Arabic (`kb/words_en/`)\n\n"
    )
    drive = InMemoryDriveBackend(initial_index, {})
    worker = FakeWorker()
    settings = Settings(kb_dir=tmp_path)

    # 1. Dry run: generates previews without mutating Drive or state file
    dry_res = await run_sync(
        settings=settings, drive=drive, worker=worker, dry_run=True, use_ai_titles=False
    )
    assert dry_res.dry_run is True
    assert len(dry_res.created) == 3
    assert len(dry_res.flagged_review) == 1  # New Words skipped
    assert drive.created_docs == []
    assert not (tmp_path / ".kb_sync_state.json").exists()
    # Poetry used deterministic title -> 0 AI calls for poetry
    assert "title:poetry_ar" not in worker.calls

    # 2. Live sync: writes 3 docs, updates kb/index and .kb_sync_state.json
    worker2 = FakeWorker()
    live_res = await run_sync(
        settings=settings, drive=drive, worker=worker2, dry_run=False, use_ai_titles=False
    )
    assert len(live_res.created) == 3
    assert len(live_res.failures) == 0
    assert len(drive.created_docs) == 3
    assert "**Total Entries:** 3" in drive.index_md
    assert live_res.total_usage.total_tokens == 160  # 70 thought + 90 word + 0 poetry

    state = json.loads((tmp_path / ".kb_sync_state.json").read_text(encoding="utf-8"))
    assert state["index_doc_id"] == "INDEX_ID"
    assert len(state["entries"]) == 2  # thought + poetry hashed

    # 3. Second sync is a clean no-op
    worker3 = FakeWorker()
    noop_res = await run_sync(settings=settings, drive=drive, worker=worker3, dry_run=False)
    assert len(noop_res.created) == 0
    assert worker3.calls == []


def test_antigravity_worker_builds_valid_sdk_configs():
    settings = Settings(api_key="dummy-key-for-config-validation")
    worker = AntigravityWorker(settings)

    cfg_strict = worker._build_config(
        system_instructions="Test",
        response_schema=WordOutput,
        task_label="test:word",
        enable_web_tools=False,
    )
    schema_obj = json.loads(cfg_strict.response_schema)
    assert schema_obj["title"] == "WordOutput"
    assert "translation" in schema_obj["properties"]
    assert len(cfg_strict.capabilities.enabled_tools) == 1
    assert cfg_strict.budget_config.max_total_tokens == settings.max_total_tokens

    cfg_web = worker._build_config(
        system_instructions="Test web",
        response_schema=MediaSummaryOutput,
        task_label="test:article",
        enable_web_tools=True,
    )
    assert len(cfg_web.capabilities.enabled_tools) == 4
