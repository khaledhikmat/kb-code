#!/usr/bin/env python3
"""Optional one-command builder & GitHub Pages publisher for the KB HTML viewer.

Reads defaults from CLI flags, environment variables, and `viewer/publish_config.json`,
incrementally syncs changed Google Docs once into the local cache, rebuilds the local
viewer and/or the filtered public viewer (`site-public/`), and optionally commits and
pushes `site-public/` to its dedicated GitHub Pages repository.

Safety guarantees:
  - Refuses to push unless `site-public/` itself is a dedicated git repository
    (`git rev-parse --show-toplevel == site-public`), so a parent directory or
    private assets repository can never be committed or pushed by accident.
  - Never pushes unless `--push` is explicitly passed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

VIEWER_DIR = Path(__file__).resolve().parent
CODE_ROOT = VIEWER_DIR.parent
DEFAULT_CONFIG_PATH = VIEWER_DIR / "publish_config.json"
DEFAULT_ASSETS_DIR = CODE_ROOT.parent / "assets"
DEFAULT_LOCAL_SITE_DIR = CODE_ROOT / ".local" / "site"
DEFAULT_PUBLIC_SITE_DIR = CODE_ROOT.parent / "site-public"
DEFAULT_CACHE_DIR = CODE_ROOT / ".local" / "cache"

# Import build_site helpers directly from sibling module
sys.path.insert(0, str(VIEWER_DIR))
from build_site import build_site, parse_section_args  # noqa: E402


def load_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def run_git(cwd: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip() or res.stdout.strip()}")
    return res


def push_public_site(
    public_dir: Path,
    remote: str,
    branch: str,
    commit_msg: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Commit and push the dedicated public_dir git repo to GitHub Pages."""
    if not (public_dir / ".git").exists():
        raise RuntimeError(
            f"{public_dir} is not initialized as its own git repository yet.\n"
            f"To connect a dedicated public GitHub Pages repo, run once:\n"
            f"  cd {public_dir}\n"
            f"  git init -b {branch}\n"
            f"  git remote add {remote} https://github.com/<your-username>/<repo-name>.git\n"
            f"  git add . && git commit -m 'Initial KB publish' && git push -u {remote} {branch}"
        )

    top = Path(run_git(public_dir, ["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
    if top != public_dir.resolve():
        raise RuntimeError(
            f"Safety abort: git root is {top}, not {public_dir.resolve()}. "
            "Refusing to commit/push a parent directory."
        )

    rem_check = run_git(public_dir, ["remote", "get-url", remote], check=False)
    if rem_check.returncode != 0:
        raise RuntimeError(
            f"Git remote '{remote}' is not configured in {public_dir}.\n"
            f"Add it with: cd {public_dir} && git remote add {remote} https://github.com/<your-username>/<repo-name>.git"
        )
    remote_url = rem_check.stdout.strip()

    status = run_git(public_dir, ["status", "--short"]).stdout.strip()
    if not status:
        print(f"No changes in {public_dir} to publish.", flush=True)
        return {"pushed": False, "reason": "no_changes", "remote_url": remote_url}

    msg = commit_msg or f"Update KB ({datetime.now().strftime('%Y-%m-%d %H:%M')})"
    print(f"Pending changes in {public_dir}:\n{status}", flush=True)

    if dry_run:
        print(f"[dry-run] Would commit '{msg}' and push to {remote}/{branch} ({remote_url}).", flush=True)
        return {"pushed": False, "reason": "dry_run", "remote_url": remote_url}

    run_git(public_dir, ["add", "-A"])
    run_git(public_dir, ["commit", "-m", msg])
    run_git(public_dir, ["push", "-u", remote, branch])
    print(f"Published to {remote}/{branch} ({remote_url}).", flush=True)
    return {"pushed": True, "commit_message": msg, "remote_url": remote_url}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build local and/or public KB HTML viewer and optionally push public site to GitHub Pages."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to publish_config.json")
    parser.add_argument(
        "--assets-dir",
        "--kb-dir",
        dest="assets_dir",
        type=Path,
        default=None,
        help="Path to local KB assets directory",
    )
    parser.add_argument("--local-site-dir", type=Path, default=None, help="Output directory for full local viewer")
    parser.add_argument("--public-site-dir", type=Path, default=None, help="Output directory for public viewer repo")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Incremental Drive export cache directory")
    parser.add_argument("--local-only", action="store_true", help="Only rebuild the full local viewer")
    parser.add_argument("--public-only", action="store_true", help="Only build the filtered public viewer")
    parser.add_argument("--push", action="store_true", help="Commit and push site-public/ to GitHub Pages")
    parser.add_argument("--dry-run", action="store_true", help="Build and preview git changes without committing/pushing")
    parser.add_argument("--skip-sync", action="store_true", help="Skip Google Drive sync and rebuild from local cache")
    parser.add_argument("--force", action="store_true", help="Force re-export all docs from Google Drive")
    parser.add_argument(
        "--exclude",
        "--exclude-sections",
        dest="exclude_sections",
        action="append",
        default=None,
        help="Override excluded sections for the public build (comma-separated or repeated)",
    )
    parser.add_argument(
        "--include",
        "--include-sections",
        dest="include_sections",
        action="append",
        default=None,
        help="Override included sections for the public build (comma-separated or repeated)",
    )
    parser.add_argument("--title", default=None, help="Override site title")
    parser.add_argument("--message", "-m", default=None, help="Custom git commit message when using --push")
    args = parser.parse_args()

    cfg = load_config(args.config)
    kb_dir = Path(
        args.assets_dir
        or cfg.get("assets_dir")
        or (os.getenv("KB_ASSETS_DIR") or "").strip()
        or (os.getenv("KB_DIR") or "").strip()
        or DEFAULT_ASSETS_DIR
    ).expanduser()
    cache_dir = Path(
        args.cache_dir
        or cfg.get("cache_dir")
        or (os.getenv("KB_CACHE_DIR") or "").strip()
        or DEFAULT_CACHE_DIR
    ).expanduser()
    local_dir = Path(
        args.local_site_dir
        or cfg.get("local_site_dir")
        or (os.getenv("KB_LOCAL_SITE_DIR") or "").strip()
        or DEFAULT_LOCAL_SITE_DIR
    ).expanduser()
    public_dir = Path(
        args.public_site_dir
        or cfg.get("public_site_dir")
        or (os.getenv("KB_PUBLIC_SITE_DIR") or "").strip()
        or DEFAULT_PUBLIC_SITE_DIR
    ).expanduser()
    title = (
        args.title
        or cfg.get("title")
        or (os.getenv("KB_SITE_TITLE") or "").strip()
        or "Knowledge Base"
    )
    git_remote = cfg.get("git_remote") or "origin"
    git_branch = cfg.get("git_branch") or "main"

    if args.exclude_sections is not None:
        pub_exclude = parse_section_args(args.exclude_sections)
    else:
        pub_exclude = set(cfg.get("public_exclude_sections") or [])

    if args.include_sections is not None:
        pub_include = parse_section_args(args.include_sections)
    else:
        pub_include = set(cfg.get("public_include_sections") or [])

    build_local = not args.public_only
    build_public = (not args.local_only) or args.push or args.dry_run

    synced_already = args.skip_sync

    # 1. Build full local viewer
    if build_local:
        print("=== Building Full Local Viewer ===", flush=True)
        res_loc = build_site(
            kb_dir=kb_dir,
            site_dir=local_dir,
            cache_dir=cache_dir,
            skip_sync=synced_already,
            force_export=args.force,
            public_mode=False,
            site_title=title,
        )
        synced_already = True  # Reuse cache for public build right after
        print(
            f"Local site ready: {res_loc['site_dir']}/index.html "
            f"({res_loc['total_entries']} entries, {res_loc['data_size_kb']} KB)\n",
            flush=True,
        )

    # 2. Build filtered public viewer
    if build_public:
        print("=== Building Public Viewer ===", flush=True)
        try:
            res_pub = build_site(
                kb_dir=kb_dir,
                site_dir=public_dir,
                cache_dir=cache_dir,
                skip_sync=synced_already,
                force_export=args.force and not build_local,
                public_mode=True,
                exclude_sections=pub_exclude,
                include_sections=pub_include,
                site_title=title,
            )
        except ValueError as exc:
            parser.error(str(exc))

        excl = ", ".join(res_pub["excluded_sections"]) or "none"
        print(
            f"Public site ready: {res_pub['site_dir']}/index.html "
            f"({res_pub['total_entries']} entries, {res_pub['data_size_kb']} KB; "
            f"excluded: {excl})\n",
            flush=True,
        )

    # 3. Optionally commit & push public site to GitHub Pages
    if args.push or args.dry_run:
        print("=== Publishing to GitHub Pages ===", flush=True)
        try:
            push_public_site(
                public_dir=public_dir,
                remote=git_remote,
                branch=git_branch,
                commit_msg=args.message,
                dry_run=args.dry_run,
            )
        except RuntimeError as exc:
            print(f"Publish error: {exc}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
