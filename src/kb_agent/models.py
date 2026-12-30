"""Typed Pydantic models for structured AI outputs, Drive items, and sync reports."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Category = Literal["concepts", "strategy", "history", "general"]
Language = Literal["ar", "en"]
SectionName = Literal[
    "youtube",
    "pdfs",
    "articles",
    "thoughts_ar",
    "thoughts_en",
    "poetry_ar",
    "words_ar",
    "words_en",
    "sayings_ar",
    "sayings_en",
]

CATEGORIES: tuple[Category, ...] = ("concepts", "strategy", "history", "general")
CATEGORIZED_SECTIONS: frozenset[str] = frozenset(
    {"youtube", "pdfs", "articles", "thoughts_ar", "thoughts_en"}
)

INPUT_FILES: dict[str, str] = {
    "youtube": "youtube-urls.txt",
    "pdfs": "pdf-files.txt",
    "articles": "article-urls.txt",
    "thoughts_ar": "thoughts_ar.txt",
    "thoughts_en": "thoughts_en.txt",
    "poetry_ar": "poetry_ar.txt",
    "words_ar": "words_ar.txt",
    "words_en": "words_en.txt",
    "sayings_ar": "sayings_ar.txt",
    "sayings_en": "sayings_en.txt",
}


# ---------------------------------------------------------------------------
# Structured Output Schemas passed to Antigravity SDK `response_schema`
# ---------------------------------------------------------------------------


class SummaryBullet(BaseModel):
    point: str = Field(description="Concise bold lead-in phrase for this takeaway.")
    detail: str = Field(description="Detailed explanation of this takeaway.")


class SummarySection(BaseModel):
    heading: str = Field(description="Logical section title without numbering prefix.")
    bullets: list[SummaryBullet] = Field(min_length=1)


class MediaSummaryOutput(BaseModel):
    """Structured summary for YouTube videos, PDFs, and web articles."""

    category: Category = Field(
        description="One of: concepts, strategy, history, general."
    )
    title: str = Field(
        description="Clean document title in the primary language of the source."
    )
    language: Language = Field(
        description="Primary language of the summary: 'ar' or 'en'."
    )
    overview: str = Field(
        description="2-4 sentence executive overview in the target language."
    )
    sections: list[SummarySection] = Field(
        min_length=1,
        description="Key themes and structured takeaways.",
    )


class ThoughtOutput(BaseModel):
    """Structured classification and light cleanup for personal thoughts."""

    category: Category = Field(
        description="One of: concepts, strategy, history, general."
    )
    title: str = Field(
        description="Concise, descriptive title in the same language as the thought."
    )
    cleaned_text: str = Field(
        description="Original thought preserved cleanly with only light spacing/punctuation cleanup; never alter meaning."
    )


class UsageExample(BaseModel):
    sentence: str = Field(description="Natural example sentence in the source language.")
    translation: str = Field(description="Accurate translation in the target language.")


class WordOutput(BaseModel):
    """Structured bilingual lexical card for words_en and words_ar."""

    translation: str = Field(
        description="Concise translations separated by ' / '."
    )
    part_of_speech_en: str = Field(
        description="English part of speech (e.g., Noun, Verb, Adjective, Phrase)."
    )
    part_of_speech_ar: str = Field(
        description="Arabic part of speech (e.g., اسم، فعل، صفة، عبارة)."
    )
    definition_and_nuance: str = Field(
        description="Clear explanation of meaning, register, and nuance."
    )
    examples: list[UsageExample] = Field(
        min_length=2,
        max_length=3,
        description="2-3 natural usage examples with translations.",
    )


class TitleOutput(BaseModel):
    """Lightweight title generator for verbatim poetry/sayings (body is never edited by LLM)."""

    title: str = Field(
        description="Short, fitting title in the same language as the text (max ~8 words)."
    )


# ---------------------------------------------------------------------------
# Pipeline & Index Models
# ---------------------------------------------------------------------------


class IndexEntry(BaseModel):
    section: str
    category: str | None = None
    title: str
    doc_id: str
    meta: str = ""
    hash: str | None = None

    @property
    def url(self) -> str:
        return f"https://docs.google.com/document/d/{self.doc_id}/edit"


class TokenUsage(BaseModel):
    prompt_tokens: int = 0
    candidate_tokens: int = 0
    thoughts_tokens: int = 0
    total_tokens: int = 0

    def add(self, other: TokenUsage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.candidate_tokens += other.candidate_tokens
        self.thoughts_tokens += other.thoughts_tokens
        self.total_tokens += other.total_tokens


class CreatedDoc(BaseModel):
    section: str
    category: str | None
    title: str
    doc_id: str
    url: str
    meta: str
    hash: str | None = None
    used_ai: bool = True
    usage: TokenUsage = Field(default_factory=TokenUsage)


class SyncFailure(BaseModel):
    section: str
    label: str
    error: str


class SyncResult(BaseModel):
    kb_dir: str
    index_doc_id: str
    index_url: str
    dry_run: bool
    created: list[CreatedDoc] = Field(default_factory=list)
    backfilled: list[IndexEntry] = Field(default_factory=list)
    skipped_indexed: int = 0
    flagged_review: list[dict] = Field(default_factory=list)
    unindexed_in_drive: list[dict] = Field(default_factory=list)
    failures: list[SyncFailure] = Field(default_factory=list)
    index_diff: str = ""
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
