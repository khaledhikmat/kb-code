"""Bounded Google Antigravity SDK workers for structured content synthesis."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Protocol, TypeVar

from google.antigravity import Agent, LocalAgentConfig, types
from google.antigravity.hooks import hooks, policy
from pydantic import BaseModel

from .config import Settings
from .models import (
    MediaSummaryOutput,
    ThoughtOutput,
    TitleOutput,
    TokenUsage,
    WordOutput,
)

logger = logging.getLogger("kb_agent.workers")

TModel = TypeVar("TModel", bound=BaseModel)


class ContentWorker(Protocol):
    """Protocol for AI content generation workers (easy to mock in unit tests)."""

    async def summarize_youtube(
        self, fetched: dict[str, Any]
    ) -> tuple[MediaSummaryOutput, TokenUsage]: ...

    async def summarize_pdf(
        self, fetched: dict[str, Any]
    ) -> tuple[MediaSummaryOutput, TokenUsage]: ...

    async def summarize_article(
        self, fetched: dict[str, Any]
    ) -> tuple[MediaSummaryOutput, TokenUsage]: ...

    async def process_thought(
        self, section: str, text: str
    ) -> tuple[ThoughtOutput, TokenUsage]: ...

    async def define_word(
        self, section: str, word: str
    ) -> tuple[WordOutput, TokenUsage]: ...

    async def generate_title(
        self, section: str, text: str
    ) -> tuple[TitleOutput, TokenUsage]: ...


def _extract_usage(agent: Agent) -> TokenUsage:
    meta = getattr(getattr(agent, "conversation", None), "total_usage", None)
    if not meta:
        return TokenUsage()
    return TokenUsage(
        prompt_tokens=int(getattr(meta, "prompt_token_count", 0) or 0),
        candidate_tokens=int(getattr(meta, "candidates_token_count", 0) or 0),
        thoughts_tokens=int(getattr(meta, "thoughts_token_count", 0) or 0),
        total_tokens=int(getattr(meta, "total_token_count", 0) or 0),
    )


def _build_audit_hook(task_label: str) -> Any:
    @hooks.post_tool_call
    async def audit_tool_call(data: Any) -> None:
        logger.info("[%s] tool call completed: %s", task_label, type(data).__name__)

    return audit_tool_call


class AntigravityWorker:
    """Runs bounded, schema-enforced Google Antigravity SDK agents per KB item."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def _build_config(
        self,
        *,
        system_instructions: str,
        response_schema: type[TModel],
        task_label: str,
        enable_web_tools: bool = False,
    ) -> LocalAgentConfig:
        if enable_web_tools:
            enabled_tools = [
                types.BuiltinTools.FINISH,
                types.BuiltinTools.READ_URL_CONTENT,
                types.BuiltinTools.SEARCH_WEB,
                types.BuiltinTools.VIEW_FILE,
            ]
            policies = [
                policy.deny_all(),
                policy.allow("finish"),
                policy.allow("read_url_content"),
                policy.allow("search_web"),
                policy.allow("view_file"),
            ]
        else:
            enabled_tools = [types.BuiltinTools.FINISH]
            policies = [
                policy.deny_all(),
                policy.allow("finish"),
            ]

        kwargs: dict[str, Any] = {
            "system_instructions": system_instructions,
            "response_schema": response_schema,
            "capabilities": types.CapabilitiesConfig(
                agent_behavior=types.AgentBehavior.AUTONOMOUS,
                enable_subagents=False,
                enabled_tools=enabled_tools,
            ),
            "policies": policies,
            "hooks": [_build_audit_hook(task_label)],
            "budget_config": types.BudgetConfig(
                max_model_calls=self.settings.max_model_calls,
                max_tool_calls=self.settings.max_tool_calls if enable_web_tools else 2,
                max_total_tokens=self.settings.max_total_tokens,
            ),
        }

        if self.settings.model:
            kwargs["model"] = self.settings.model
        if self.settings.use_vertex:
            kwargs["vertex"] = True
            if self.settings.api_key:
                kwargs["api_key"] = self.settings.api_key
            if self.settings.vertex_project:
                kwargs["project"] = self.settings.vertex_project
            if self.settings.vertex_location:
                kwargs["location"] = self.settings.vertex_location
        elif self.settings.api_key:
            kwargs["api_key"] = self.settings.api_key

        return LocalAgentConfig(**kwargs)

    async def _run_structured(
        self,
        *,
        prompt: Any,
        system_instructions: str,
        schema: type[TModel],
        task_label: str,
        enable_web_tools: bool = False,
    ) -> tuple[TModel, TokenUsage]:
        config = self._build_config(
            system_instructions=system_instructions,
            response_schema=schema,
            task_label=task_label,
            enable_web_tools=enable_web_tools,
        )
        async with Agent(config=config) as agent:
            response = await agent.chat(prompt)

            raw = await response.structured_output()
            usage = _extract_usage(agent)

            stop_reason = getattr(response, "stop_reason", None)
            if stop_reason and stop_reason != types.StopReason.UNSPECIFIED:
                logger.warning("[%s] agent stopped early: %s", task_label, stop_reason)

            if raw is None:
                text = (await response.text()).strip()
                usage = _extract_usage(agent)
                if not text:
                    raise RuntimeError(
                        f"Agent returned empty structured output (stop_reason={stop_reason})."
                    )
                raw = json.loads(text)

            if isinstance(raw, schema):
                return raw, usage
            return schema.model_validate(raw), usage

    async def summarize_youtube(
        self, fetched: dict[str, Any]
    ) -> tuple[MediaSummaryOutput, TokenUsage]:
        transcript = (fetched.get("transcript") or "")[:60_000]
        prompt = (
            "Classify and summarize this YouTube video for a personal knowledge base.\n"
            "Write the summary in the video's primary language (Arabic if Arabic, English if English).\n"
            "Classify `category` into one of: concepts, strategy, history, general.\n\n"
            f"Video Title: {fetched.get('title')}\n"
            f"Channel: {fetched.get('channel')}\n"
            f"Publish Date: {fetched.get('publish_date')}\n"
            f"URL: {fetched.get('canonical_url')}\n"
            f"Language Hint: {fetched.get('language') or fetched.get('transcript_lang') or 'unknown'}\n"
            f"Description:\n{fetched.get('description') or '(none)'}\n\n"
            f"Transcript:\n{transcript or '(no transcript available; use title and description)'}"
        )
        return await self._run_structured(
            prompt=prompt,
            system_instructions=(
                "You are a precise bilingual (Arabic/English) knowledge base editor. "
                "Produce thorough, faithful, well-structured summaries with zero fabrication."
            ),
            schema=MediaSummaryOutput,
            task_label=f"youtube:{fetched.get('video_id')}",
        )

    async def summarize_pdf(
        self, fetched: dict[str, Any]
    ) -> tuple[MediaSummaryOutput, TokenUsage]:
        base_prompt = (
            "Classify and summarize this PDF document for a personal knowledge base.\n"
            "Keep the original document title or a clean version of it. Summarize in the PDF's primary language.\n"
            "Classify `category` into one of: concepts, strategy, history, general.\n\n"
            f"Filename: {fetched.get('filename')}\n"
            f"Pages: {fetched.get('pages')}\n"
        )
        if fetched.get("needs_visual_read") and fetched.get("path"):
            pdf_doc = types.Document.from_file(Path(fetched["path"]))
            prompt: Any = [base_prompt + "Read the attached PDF directly.", pdf_doc]
        else:
            extracted = (fetched.get("text") or "")[:80_000]
            prompt = f"{base_prompt}\nExtracted Text:\n{extracted}"

        return await self._run_structured(
            prompt=prompt,
            system_instructions=(
                "You are a precise bilingual (Arabic/English) knowledge base editor. "
                "Extract key themes and takeaways accurately from PDFs."
            ),
            schema=MediaSummaryOutput,
            task_label=f"pdf:{fetched.get('filename')}",
        )

    async def summarize_article(
        self, fetched: dict[str, Any]
    ) -> tuple[MediaSummaryOutput, TokenUsage]:
        needs_web = bool(fetched.get("needs_browser_fallback"))
        url = fetched["url"]
        if needs_web:
            prompt = (
                f"Fetch and summarize the article at {url} using `read_url_content` "
                "(or `search_web` if needed) for a personal knowledge base.\n"
                "Summarize in the article's primary language (Arabic or English).\n"
                "Classify `category` into one of: concepts, strategy, history, general."
            )
        else:
            body = (fetched.get("text") or "")[:60_000]
            prompt = (
                "Classify and summarize this web article for a personal knowledge base.\n"
                "Summarize in the article's primary language (Arabic or English).\n"
                "Classify `category` into one of: concepts, strategy, history, general.\n\n"
                f"URL: {url}\n"
                f"Page Title: {fetched.get('title')}\n\n"
                f"Extracted Text:\n{body}"
            )

        return await self._run_structured(
            prompt=prompt,
            system_instructions=(
                "You are a precise bilingual (Arabic/English) knowledge base editor. "
                "Produce concise, faithful summaries of articles."
            ),
            schema=MediaSummaryOutput,
            task_label=f"article:{url[:40]}",
            enable_web_tools=needs_web,
        )

    async def process_thought(
        self, section: str, text: str
    ) -> tuple[ThoughtOutput, TokenUsage]:
        lang_hint = "Arabic" if section == "thoughts_ar" else "English"
        prompt = (
            f"Classify this personal {lang_hint} thought into one of: concepts, strategy, history, general.\n"
            f"Create a concise descriptive {lang_hint} title.\n"
            "Return the full thought in `cleaned_text` preserving the author's exact voice and meaning "
            "(light spacing/punctuation cleanup only; never rewrite or drop sentences).\n\n"
            f"Thought:\n{text}"
        )
        return await self._run_structured(
            prompt=prompt,
            system_instructions=(
                "You organize personal notes into a knowledge base without altering the author's meaning."
            ),
            schema=ThoughtOutput,
            task_label=f"thought:{section}",
        )

    async def define_word(
        self, section: str, word: str
    ) -> tuple[WordOutput, TokenUsage]:
        if section == "words_en":
            direction = "English word/phrase to Arabic"
            ex_rule = "Write 3 natural English example sentences, each with an accurate Arabic translation."
        else:
            direction = "Arabic word/phrase to English"
            ex_rule = "Write 3 natural Arabic example sentences, each with an accurate English translation."

        prompt = (
            f"Create a concise, accurate bilingual lexical entry ({direction}) for: {word}\n"
            f"{ex_rule}"
        )
        return await self._run_structured(
            prompt=prompt,
            system_instructions=(
                "You are an expert English-Arabic lexicographer creating crisp vocabulary cards."
            ),
            schema=WordOutput,
            task_label=f"word:{word}",
        )

    async def generate_title(
        self, section: str, text: str
    ) -> tuple[TitleOutput, TokenUsage]:
        lang_hint = "Arabic" if section.endswith("_ar") else "English"
        prompt = (
            f"Create a short, fitting {lang_hint} title (max ~7 words) for this {section} entry:\n\n"
            f"{text[:1500]}"
        )
        return await self._run_structured(
            prompt=prompt,
            system_instructions="Return only a concise, fitting title in the same language as the input.",
            schema=TitleOutput,
            task_label=f"title:{section}",
        )
