"""Optional background file-watcher daemon using watchfiles / Antigravity SDK triggers."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from watchfiles import awatch

from .config import Settings
from .drive import DriveBackend
from .models import INPUT_FILES
from .pipeline import run_sync
from .workers import ContentWorker

logger = logging.getLogger("kb_agent.watcher")

TRACKED_FILENAMES: frozenset[str] = frozenset(INPUT_FILES.values())


async def watch_kb_folder(
    *,
    settings: Settings,
    drive: DriveBackend,
    worker: ContentWorker,
    dry_run: bool = False,
    debounce_seconds: float = 3.0,
    use_ai_titles: bool = True,
) -> None:
    """Watch the 10 tracked KB .txt files and run incremental sync on modifications."""
    kb_dir = settings.kb_dir.resolve()
    logger.info("Watching %s for changes to %d KB input files...", kb_dir, len(TRACKED_FILENAMES))
    print(f"Watching {kb_dir} for changes to: {', '.join(sorted(TRACKED_FILENAMES))}")
    print("Press Ctrl+C to stop.")

    debounce_ms = max(500, int(debounce_seconds * 1000))
    async for changes in awatch(kb_dir, debounce=debounce_ms, recursive=False):
        relevant = [
            Path(path).name
            for _, path in changes
            if Path(path).name in TRACKED_FILENAMES
        ]
        if not relevant:
            continue

        print(f"\n[watch] Detected edit in {', '.join(sorted(set(relevant)))}; running sync...")
        try:
            res = await run_sync(
                settings=settings,
                drive=drive,
                worker=worker,
                dry_run=dry_run,
                use_ai_titles=use_ai_titles,
            )
            if not res.created and not res.failures:
                print("[watch] No truly new entries found.")
            else:
                print(
                    f"[watch] Created={len(res.created)}, Failures={len(res.failures)}, "
                    f"Tokens={res.total_usage.total_tokens}"
                )
                for doc in res.created:
                    print(f"  + [{doc.section}] {doc.title} -> {doc.url}")
                for fail in res.failures:
                    print(f"  ! [{fail.section}] {fail.label}: {fail.error}")
        except Exception as exc:
            logger.exception("Sync failed during watch loop")
            print(f"[watch] Error: {exc}")
        await asyncio.sleep(0.1)
