"""Configuration and environment loading for kb_agent."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

CODE_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ASSETS_DIR = CODE_ROOT.parent / "assets"
DEFAULT_PUBLIC_SITE_DIR = CODE_ROOT.parent / "site-public"
DEFAULT_LOCAL_SITE_DIR = CODE_ROOT / ".local" / "site"
DEFAULT_CACHE_DIR = CODE_ROOT / ".local" / "cache"
DEFAULT_KB_DIR = DEFAULT_ASSETS_DIR
STATE_FILENAME = ".kb_sync_state.json"

BackendMode = Literal["auto", "cli", "api"]


def resolve_cli_binary(name: str, env_var: str) -> str:
    """Resolve gdocs/gdrive from env var, PATH, or Antigravity plugin install paths."""
    explicit = (os.getenv(env_var) or "").strip()
    if explicit:
        return explicit
    on_path = shutil.which(name)
    if on_path:
        return on_path
    home = Path.home()
    candidates = [
        home / ".gemini" / "antigravity" / "bin" / name,
        home / ".gemini" / "config" / "plugins" / name / "skills" / name / "scripts" / name,
    ]
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            return str(candidate)
    return name


@dataclass(slots=True)
class Settings:
    kb_dir: Path = DEFAULT_ASSETS_DIR
    code_dir: Path = CODE_ROOT
    public_site_dir: Path = DEFAULT_PUBLIC_SITE_DIR
    local_site_dir: Path = DEFAULT_LOCAL_SITE_DIR
    cache_dir: Path = DEFAULT_CACHE_DIR
    site_title: str | None = None
    kb_folder_id: str | None = None
    backend: BackendMode = "auto"
    google_credentials_path: Path = CODE_ROOT / "credentials.json"
    google_token_path: Path = CODE_ROOT / "token.json"
    gdocs_bin: str = "gdocs"
    gdrive_bin: str = "gdrive"
    timezone: str = "America/Chicago"

    # Google Antigravity SDK model / auth settings
    model: str | None = None
    api_key: str | None = None
    use_vertex: bool = False
    vertex_project: str | None = None
    vertex_location: str | None = None

    # Execution & safety budgets (per item)
    concurrency: int = 4
    max_model_calls: int = 6
    max_tool_calls: int = 10
    max_total_tokens: int = 120_000

    @property
    def viewer_dir(self) -> Path:
        return self.code_dir / "viewer"

    @classmethod
    def from_env(
        cls,
        *,
        kb_dir: Path | None = None,
        public_site_dir: Path | None = None,
        backend: BackendMode | None = None,
        model: str | None = None,
        kb_folder_id: str | None = None,
        concurrency: int | None = None,
    ) -> Settings:
        # Load local .env files if present without overriding explicit shell env vars
        for candidate in (CODE_ROOT / ".env", (kb_dir or DEFAULT_ASSETS_DIR) / ".env"):
            if candidate.exists():
                load_dotenv(candidate, override=False)

        resolved_assets_dir = Path(
            kb_dir
            or (os.getenv("KB_ASSETS_DIR") or "").strip()
            or (os.getenv("KB_DIR") or "").strip()
            or DEFAULT_ASSETS_DIR
        ).expanduser()
        resolved_public_dir = Path(
            public_site_dir
            or (os.getenv("KB_PUBLIC_SITE_DIR") or "").strip()
            or DEFAULT_PUBLIC_SITE_DIR
        ).expanduser()
        resolved_local_dir = Path(
            (os.getenv("KB_LOCAL_SITE_DIR") or "").strip() or DEFAULT_LOCAL_SITE_DIR
        ).expanduser()
        resolved_cache_dir = Path(
            (os.getenv("KB_CACHE_DIR") or "").strip() or DEFAULT_CACHE_DIR
        ).expanduser()

        raw_backend = (backend or os.getenv("KB_DRIVE_BACKEND") or "auto").strip().lower()
        if raw_backend not in ("auto", "cli", "api"):
            raise ValueError(f"Unsupported backend {raw_backend!r}; expected auto, cli, or api.")

        creds = Path(
            (os.getenv("KB_GOOGLE_CREDENTIALS") or "").strip() or (CODE_ROOT / "credentials.json")
        ).expanduser()
        token = Path(
            (os.getenv("KB_GOOGLE_TOKEN") or "").strip() or (CODE_ROOT / "token.json")
        ).expanduser()

        use_vertex = os.getenv("KB_USE_VERTEX", "").strip().lower() in ("1", "true", "yes")
        resolved_model = model or (os.getenv("KB_MODEL") or "").strip() or None
        resolved_api_key = (os.getenv("GEMINI_API_KEY") or "").strip() or None
        resolved_title = (os.getenv("KB_SITE_TITLE") or "").strip() or None

        return cls(
            kb_dir=resolved_assets_dir,
            code_dir=CODE_ROOT,
            public_site_dir=resolved_public_dir,
            local_site_dir=resolved_local_dir,
            cache_dir=resolved_cache_dir,
            site_title=resolved_title,
            kb_folder_id=kb_folder_id or (os.getenv("KB_FOLDER_ID") or "").strip() or None,
            backend=raw_backend,  # type: ignore[arg-type]
            google_credentials_path=creds,
            google_token_path=token,
            gdocs_bin=resolve_cli_binary("gdocs", "GDOCS_BIN"),
            gdrive_bin=resolve_cli_binary("gdrive", "GDRIVE_BIN"),
            timezone=os.getenv("KB_TIMEZONE", "America/Chicago"),
            model=resolved_model,
            api_key=resolved_api_key,
            use_vertex=use_vertex,
            vertex_project=(os.getenv("KB_VERTEX_PROJECT") or "").strip() or None,
            vertex_location=(os.getenv("KB_VERTEX_LOCATION") or "").strip() or None,
            concurrency=concurrency or int(os.getenv("KB_CONCURRENCY", "4")),
        )
