"""CLI entrypoint for kb-agent."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .config import BackendMode, Settings
from .diff import compute_diff, count_diff_totals, format_human_diff
from .drive import create_drive_backend, run_google_oauth_flow
from .pipeline import run_sync
from .watcher import watch_kb_folder
from .workers import AntigravityWorker


def _cmd_doctor(settings: Settings) -> int:
    import importlib.metadata

    print("=== kb-agent Doctor ===")
    print(f"Assets Directory   : {settings.kb_dir} ({'OK' if settings.kb_dir.exists() else 'MISSING'})")
    print(f"Code Directory     : {settings.code_dir} (OK)")
    print(f"Public Site Dir    : {settings.public_site_dir} ({'OK' if settings.public_site_dir.exists() else 'MISSING'})")
    print(f"Local Site / Cache : {settings.local_site_dir} | {settings.cache_dir}")
    try:
        agy_ver = importlib.metadata.version("google-antigravity")
        print(f"google-antigravity : {agy_ver} (OK)")
    except importlib.metadata.PackageNotFoundError:
        print("google-antigravity : NOT INSTALLED")

    # Model credentials
    if settings.use_vertex:
        print(
            f"Model Auth         : Vertex AI (project={settings.vertex_project or 'Express'}, "
            f"location={settings.vertex_location or 'default'})"
        )
    elif settings.api_key:
        print("Model Auth         : GEMINI_API_KEY configured (OK)")
    else:
        print(
            "Model Auth         : GEMINI_API_KEY NOT SET "
            "(get one at https://aistudio.google.com/app/api-keys and add to kb_agent/.env)"
        )

    print(f"Model Override     : {settings.model or '(SDK default: gemini-3.8-flash)'}")

    # Drive backends
    has_gdrive = bool(shutil.which(settings.gdrive_bin) or Path(settings.gdrive_bin).exists())
    has_gdocs = bool(shutil.which(settings.gdocs_bin) or Path(settings.gdocs_bin).exists())
    has_creds = settings.google_credentials_path.exists()
    has_token = settings.google_token_path.exists()

    print(
        f"Drive CLI Backend  : gdrive={'OK' if has_gdrive else 'missing'} ({settings.gdrive_bin}), "
        f"gdocs={'OK' if has_gdocs else 'missing'} ({settings.gdocs_bin})"
    )
    print(
        f"Drive API Backend  : credentials={'OK' if has_creds else 'missing'} ({settings.google_credentials_path}), "
        f"token={'OK' if has_token else 'missing'} ({settings.google_token_path})"
    )

    try:
        backend = create_drive_backend(settings)
        print(f"Active Backend     : {backend.backend_name} (READY)")
    except Exception as exc:
        print(f"Active Backend     : NOT READY ({exc})")

    # Helper binaries
    for tool in ("yt-dlp", "pdftotext", "pdfinfo"):
        path = shutil.which(tool)
        print(f"Helper `{tool:9s}` : {path or 'missing'}")

    return 0


def _cmd_diff(args: argparse.Namespace, settings: Settings) -> int:
    drive = create_drive_backend(settings)
    report = compute_diff(
        kb_dir=settings.kb_dir,
        drive=drive,
        kb_folder_id=settings.kb_folder_id,
        index_file=Path(args.index_file) if args.index_file else None,
    )
    if args.json:
        # Omit large raw index_markdown in JSON output for parity with kb_diff.py
        out = {k: v for k, v in report.items() if k not in ("index_markdown", "folder_ids")}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(format_human_diff(report))
    return 0


def _cmd_sync(args: argparse.Namespace, settings: Settings) -> int:
    drive = create_drive_backend(settings)
    worker = AntigravityWorker(settings)
    res = asyncio.run(
        run_sync(
            settings=settings,
            drive=drive,
            worker=worker,
            dry_run=args.dry_run,
            backfill_unindexed=args.backfill_unindexed,
            use_ai_titles=not args.no_ai_titles,
        )
    )

    if args.json:
        print(res.model_dump_json(indent=2))
        return 1 if res.failures else 0

    mode = "[DRY RUN] " if res.dry_run else ""
    if not res.created and not res.backfilled and not res.failures:
        print(f"{mode}Knowledge base is already up to date.")
        print(
            f"Skipped (indexed): {res.skipped_indexed} | "
            f"Unindexed in Drive: {len(res.unindexed_in_drive)} | "
            f"Flagged review: {len(res.flagged_review)}"
        )
        print(f"Index: {res.index_url}")
        return 0

    print(f"=== {mode}KB Sync Summary ===")
    print(f"Created          : {len(res.created)}")
    print(f"Backfilled       : {len(res.backfilled)}")
    print(f"Skipped (indexed): {res.skipped_indexed}")
    print(f"Flagged review   : {len(res.flagged_review)}")
    print(f"Failures         : {len(res.failures)}")
    print(
        f"Token usage      : total={res.total_usage.total_tokens} "
        f"(prompt={res.total_usage.prompt_tokens}, output={res.total_usage.candidate_tokens}, "
        f"thoughts={res.total_usage.thoughts_tokens})"
    )
    print(f"Index            : {res.index_url}")

    if res.created:
        print("\nCreated Docs:")
        for doc in res.created:
            cat = f"/{doc.category}" if doc.category else ""
            print(f"  - [{doc.section}{cat}] {doc.title}: {doc.url}")

    if res.backfilled:
        print("\nBackfilled Docs:")
        for b in res.backfilled:
            print(f"  - [{b.section}] {b.title}: {b.url}")

    if res.flagged_review:
        print("\nFlagged for Review (Skipped):")
        for rev in res.flagged_review:
            label = rev.get("word") or rev.get("url") or rev.get("entry") or str(rev)
            print(f"  - [{rev['section']}] {label}: {rev.get('reason', '')}")

    if res.failures:
        print("\nFailures:")
        for fail in res.failures:
            print(f"  - [{fail.section}] {fail.label}: {fail.error}")

    if res.index_diff:
        print("\nkb/index Diff:")
        print(res.index_diff)

    return 1 if res.failures else 0


def _cmd_watch(args: argparse.Namespace, settings: Settings) -> int:
    drive = create_drive_backend(settings)
    worker = AntigravityWorker(settings)
    try:
        asyncio.run(
            watch_kb_folder(
                settings=settings,
                drive=drive,
                worker=worker,
                dry_run=args.dry_run,
                debounce_seconds=args.debounce,
                use_ai_titles=not args.no_ai_titles,
            )
        )
    except KeyboardInterrupt:
        print("\nStopped watcher.")
    return 0


def _cmd_auth_google(args: argparse.Namespace, settings: Settings) -> int:
    creds_path = Path(args.credentials).expanduser() if args.credentials else settings.google_credentials_path
    token_path = Path(args.token).expanduser() if args.token else settings.google_token_path
    saved = run_google_oauth_flow(creds_path, token_path)
    print(f"Saved Google Drive OAuth token to {saved}")
    return 0


def _cmd_publish(args: argparse.Namespace, settings: Settings) -> int:
    publish_script = settings.viewer_dir / "publish_site.py"
    if not publish_script.exists():
        print(f"publish_site.py not found at {publish_script}", file=sys.stderr)
        return 1
    cmd = [
        sys.executable,
        str(publish_script),
        "--assets-dir",
        str(settings.kb_dir),
        "--local-site-dir",
        str(settings.local_site_dir),
        "--public-site-dir",
        str(settings.public_site_dir),
        "--cache-dir",
        str(settings.cache_dir),
    ]
    if settings.site_title:
        cmd.extend(["--title", settings.site_title])
    if args.local_only:
        cmd.append("--local-only")
    elif args.push:
        cmd.append("--push")
    else:
        cmd.append("--dry-run")
    if args.exclude:
        cmd.extend(["--exclude", args.exclude])
    env = dict(os.environ)
    env["KB_GOOGLE_TOKEN"] = str(settings.google_token_path)
    return subprocess.run(cmd, env=env).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kb-agent",
        description="Deterministic KB sync pipeline + Google Antigravity SDK workers.",
    )
    parser.add_argument(
        "--assets-dir",
        "--kb-dir",
        dest="kb_dir",
        type=Path,
        default=None,
        help="Path to KB assets folder containing .txt files and .kb_sync_state.json",
    )
    parser.add_argument(
        "--public-site-dir",
        type=Path,
        default=None,
        help="Path to public HTML viewer git repo (site-public)",
    )
    parser.add_argument(
        "--backend",
        choices=("auto", "cli", "api"),
        default=None,
        help="Google Drive backend (default: auto)",
    )
    parser.add_argument("--model", default=None, help="Override Gemini model ID")
    parser.add_argument("--kb-folder-id", default=None, help="Explicit Drive kb/ folder ID")
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check SDK, credentials, Drive backend, and helper binaries")

    p_diff = sub.add_parser("diff", help="Dry-run diff of local KB files against Google Drive")
    p_diff.add_argument("--json", action="store_true", help="Output JSON")
    p_diff.add_argument("--index-file", default=None, help="Optional local markdown export of kb/index")

    p_sync = sub.add_parser("sync", help="Sync newly added KB entries to Google Docs and kb/index")
    p_sync.add_argument("--dry-run", action="store_true", help="Generate summaries without writing to Drive")
    p_sync.add_argument(
        "--backfill-unindexed",
        action="store_true",
        help="Also add Drive docs missing from kb/index",
    )
    p_sync.add_argument(
        "--no-ai-titles",
        action="store_true",
        help="Use deterministic first-line titles for poetry/sayings (0 AI calls)",
    )
    p_sync.add_argument("--concurrency", type=int, default=None, help="Max parallel items (default: 4)")
    p_sync.add_argument("--json", action="store_true", help="Output JSON report")

    p_watch = sub.add_parser("watch", help="Watch KB .txt files and auto-sync changes")
    p_watch.add_argument("--dry-run", action="store_true", help="Run watcher in dry-run mode")
    p_watch.add_argument("--debounce", type=float, default=3.0, help="Debounce seconds (default: 3.0)")
    p_watch.add_argument("--no-ai-titles", action="store_true", help="Use deterministic titles for poetry/sayings")

    p_auth = sub.add_parser("auth-google", help="Run one-time OAuth2 login for direct Google Drive API")
    p_auth.add_argument("--credentials", default=None, help="Path to OAuth desktop credentials.json")
    p_auth.add_argument("--token", default=None, help="Output path for token.json")

    p_pub = sub.add_parser("publish", help="Build local/public HTML viewer and optionally push")
    mode_grp = p_pub.add_mutually_exclusive_group()
    mode_grp.add_argument("--local-only", action="store_true", help="Rebuild local site/ only")
    mode_grp.add_argument("--dry-run", action="store_true", help="Build local + public without pushing")
    mode_grp.add_argument("--push", action="store_true", help="Build local + public and push site-public/")
    p_pub.add_argument("--exclude", default=None, help="Comma-separated sections to exclude from public site")

    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    backend_arg: BackendMode | None = args.backend
    settings = Settings.from_env(
        kb_dir=args.kb_dir,
        public_site_dir=args.public_site_dir,
        backend=backend_arg,
        model=args.model,
        kb_folder_id=args.kb_folder_id,
        concurrency=getattr(args, "concurrency", None),
    )

    try:
        if args.command == "doctor":
            code = _cmd_doctor(settings)
        elif args.command == "diff":
            code = _cmd_diff(args, settings)
        elif args.command == "sync":
            code = _cmd_sync(args, settings)
        elif args.command == "watch":
            code = _cmd_watch(args, settings)
        elif args.command == "auth-google":
            code = _cmd_auth_google(args, settings)
        elif args.command == "publish":
            code = _cmd_publish(args, settings)
        else:
            parser.error(f"Unknown command: {args.command}")
            code = 2
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)

    sys.exit(code)


if __name__ == "__main__":
    main()
