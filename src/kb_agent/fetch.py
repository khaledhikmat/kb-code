"""Source material fetchers for YouTube, local/remote PDFs, and web articles."""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any


def _yt_dlp_cmd() -> list[str]:
    """Prefer the venv's Python `yt_dlp` module (stays fresher than system yt-dlp)."""
    try:
        import yt_dlp  # noqa: F401

        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return ["yt-dlp"]


def format_duration_ar(seconds: int | float | None) -> str:
    if not seconds:
        return "غير محدد"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h} ساعة" if h > 2 else ("ساعتان" if h == 2 else "ساعة"))
    if m:
        parts.append(f"{m} دقيقة" if m > 10 or m == 1 else f"{m} دقائق")
    if s or not parts:
        parts.append(f"{s} ثانية" if s > 10 or s == 1 else f"{s} ثوانٍ")
    return " و".join(parts)


def format_duration_en(seconds: int | float | None) -> str:
    if not seconds:
        return "Unknown"
    total = int(seconds)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s"


def clean_vtt(vtt_text: str) -> str:
    lines: list[str] = []
    prev = ""
    for raw in vtt_text.splitlines():
        line = raw.strip()
        if (
            not line
            or line.startswith("WEBVTT")
            or line.startswith("Kind:")
            or line.startswith("Language:")
            or "-->" in line
            or line.isdigit()
        ):
            continue
        line = re.sub(r"<[^>]+>", "", line)
        line = html.unescape(line).strip()
        if not line or line == prev:
            continue
        if prev and line.startswith(prev):
            delta = line[len(prev) :].strip()
            if delta:
                lines.append(delta)
        else:
            lines.append(line)
        prev = line
    return "\n".join(lines)


def fetch_youtube(url: str) -> dict[str, Any]:
    yt_cmd = _yt_dlp_cmd()
    base_flags = ["--skip-download", "--no-playlist", "--ignore-no-formats-error"]
    meta_proc = subprocess.run(
        [*yt_cmd, "--dump-json", *base_flags, url],
        capture_output=True,
        text=True,
    )
    if meta_proc.returncode != 0:
        # Fallback: retry with alternate YouTube player clients when web client is gated
        meta_proc = subprocess.run(
            [
                *yt_cmd,
                "--dump-json",
                *base_flags,
                "--extractor-args",
                "youtube:player_client=android,tv_simply,web",
                url,
            ],
            capture_output=True,
            text=True,
        )
    if meta_proc.returncode != 0:
        raise RuntimeError(f"yt-dlp metadata failed: {meta_proc.stderr.strip()}")
    meta = json.loads(meta_proc.stdout)

    upload_date = meta.get("upload_date", "")
    if len(upload_date) == 8:
        upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"

    transcript = ""
    transcript_lang = None
    with tempfile.TemporaryDirectory() as tmpdir:
        subprocess.run(
            [
                *yt_cmd,
                *base_flags,
                "--write-sub",
                "--write-auto-sub",
                "--sub-lang",
                "ar,en",
                "--sub-format",
                "vtt",
                "-o",
                os.path.join(tmpdir, "sub.%(ext)s"),
                url,
            ],
            capture_output=True,
            text=True,
        )
        vtt_files = sorted(Path(tmpdir).glob("*.vtt"))
        preferred = None
        for vf in vtt_files:
            if ".ar." in vf.name:
                preferred = vf
                transcript_lang = "ar"
                break
        if not preferred and vtt_files:
            preferred = vtt_files[0]
            parts = preferred.name.split(".")
            transcript_lang = parts[-2] if len(parts) >= 3 else "unknown"
        if preferred:
            transcript = clean_vtt(preferred.read_text(encoding="utf-8", errors="replace"))

    return {
        "video_id": meta.get("id"),
        "canonical_url": f"https://www.youtube.com/watch?v={meta.get('id')}",
        "title": meta.get("title") or "Untitled Video",
        "channel": meta.get("channel") or meta.get("uploader") or "Unknown",
        "publish_date": upload_date or "Unknown",
        "duration_seconds": meta.get("duration"),
        "duration_ar": format_duration_ar(meta.get("duration")),
        "duration_en": format_duration_en(meta.get("duration")),
        "language": meta.get("language"),
        "description": (meta.get("description") or "")[:2000],
        "transcript_lang": transcript_lang,
        "transcript_chars": len(transcript),
        "transcript": transcript,
    }


def fetch_pdf(target: str, kb_dir: Path) -> dict[str, Any]:
    p = Path(target).expanduser()
    if not p.is_absolute():
        p = kb_dir / p
    if not p.exists():
        raise FileNotFoundError(f"PDF not found at {p}")

    proc = subprocess.run(["pdftotext", str(p), "-"], capture_output=True, text=True)
    text = proc.stdout.strip() if proc.returncode == 0 else ""

    pages = None
    info = subprocess.run(["pdfinfo", str(p)], capture_output=True, text=True)
    if info.returncode == 0:
        m = re.search(r"Pages:\s*(\d+)", info.stdout)
        if m:
            pages = int(m.group(1))

    needs_visual_read = len(text) < 200
    return {
        "path": str(p),
        "filename": p.name,
        "title_guess": p.stem,
        "pages": pages,
        "extracted_chars": len(text),
        "needs_visual_read": needs_visual_read,
        "text": text,
    }


def fetch_article(url: str) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
            )
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return {
            "url": url,
            "title": "",
            "extracted_chars": 0,
            "needs_browser_fallback": True,
            "fetch_error": str(exc),
            "text": "",
        }

    title_m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
    title = (
        html.unescape(re.sub(r"\s+", " ", title_m.group(1))).strip()
        if title_m
        else ""
    )

    cleaned = re.sub(
        r"<(script|style|noscript|svg|nav|footer|header)[^>]*>.*?</\1>",
        " ",
        raw,
        flags=re.IGNORECASE | re.DOTALL,
    )
    cleaned = re.sub(
        r"</(p|div|h1|h2|h3|h4|li|br|article|section)>",
        "\n",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in cleaned.splitlines()]
    text = "\n".join(ln for ln in lines if ln)

    return {
        "url": url,
        "title": title,
        "extracted_chars": len(text),
        "needs_browser_fallback": len(text) < 400,
        "text": text,
    }


async def fetch_youtube_async(url: str) -> dict[str, Any]:
    return await asyncio.to_thread(fetch_youtube, url)


async def fetch_pdf_async(target: str, kb_dir: Path) -> dict[str, Any]:
    return await asyncio.to_thread(fetch_pdf, target, kb_dir)


async def fetch_article_async(url: str) -> dict[str, Any]:
    return await asyncio.to_thread(fetch_article, url)
