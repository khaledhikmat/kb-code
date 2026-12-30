"""Pluggable Google Drive / Docs backends (CLI and direct Google Drive API v3)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, Protocol

from .config import Settings
from .render import is_rtl_markdown, markdown_to_rtl_html

FOLDER_MIME = "application/vnd.google-apps.folder"
DOC_MIME = "application/vnd.google-apps.document"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]


class DriveBackend(Protocol):
    backend_name: str

    def discover_kb_tree(
        self, kb_folder_id: str | None = None
    ) -> tuple[str, str | None, dict[str, list[dict[str, Any]]], dict[str, str]]:
        """Return (kb_folder_id, index_doc_id, docs_by_section, folder_ids_by_path)."""
        ...

    def ensure_folder(
        self,
        kb_folder_id: str,
        rel_parts: tuple[str, ...],
        folder_cache: dict[str, str],
    ) -> str:
        """Ensure nested folder path under kb/ exists and return the leaf folder ID."""
        ...

    def pull_doc_markdown(self, doc_id: str) -> str:
        """Export a Google Doc as Markdown text."""
        ...

    def create_doc_from_markdown(self, title: str, markdown: str, folder_id: str) -> str:
        """Create a native Google Doc from Markdown in folder_id and return its doc ID."""
        ...

    def update_doc_markdown(self, doc_id: str, markdown: str) -> None:
        """Update an existing Google Doc (e.g., kb/index) from Markdown."""
        ...


def _extract_id_from_cli_output(output: str) -> str:
    text = output.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
            for key in ("id", "documentId", "document_id", "fileId", "file_id"):
                if data.get(key):
                    return str(data[key])
        except json.JSONDecodeError:
            pass
    m_url = re.search(r"/document/d/([a-zA-Z0-9_-]+)", text)
    if m_url:
        return m_url.group(1)
    m_folder = re.search(r"/folders/([a-zA-Z0-9_-]+)", text)
    if m_folder:
        return m_folder.group(1)
    m_id = re.search(r"\b(?:id|ID)[:=\s]+([a-zA-Z0-9_-]{15,})\b", text)
    if m_id:
        return m_id.group(1)
    raise RuntimeError(f"Could not extract Google Drive/Doc ID from CLI output:\n{text}")


class CliDriveBackend:
    """Google Drive & Docs backend wrapping the `gdrive` and `gdocs` CLIs."""

    backend_name = "cli"

    def __init__(self, gdrive_bin: str = "gdrive", gdocs_bin: str = "gdocs") -> None:
        self.gdrive_bin = gdrive_bin
        self.gdocs_bin = gdocs_bin

    def _run(self, cmd: list[str]) -> str:
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode != 0:
            err = res.stderr.strip() or res.stdout.strip()
            raise RuntimeError(f"Command failed ({' '.join(cmd)}): {err}")
        return res.stdout

    def discover_kb_tree(
        self, kb_folder_id: str | None = None
    ) -> tuple[str, str | None, dict[str, list[dict[str, Any]]], dict[str, str]]:
        if not kb_folder_id:
            raw = self._run(
                [self.gdrive_bin, "readonly", "search", "--name-exact", "kb", "--json"]
            )
            items = json.loads(raw) or []
            folders = [x for x in items if x.get("mimeType") == FOLDER_MIME]
            if not folders:
                raise RuntimeError("Could not find 'kb' folder in Google Drive.")
            kb_folder_id = folders[0]["id"]

        root_items = (
            json.loads(
                self._run(
                    [self.gdrive_bin, "readonly", "ls", kb_folder_id, "--max", "0", "--json"]
                )
            )
            or []
        )
        index_doc_id: str | None = None
        docs_by_section: dict[str, list[dict[str, Any]]] = defaultdict(list)
        folder_ids_by_path: dict[str, str] = {"kb": kb_folder_id}
        section_folders: dict[str, str] = {}

        for item in root_items:
            name = item.get("name", "")
            mime = item.get("mimeType", "")
            if name == "index" and mime == DOC_MIME:
                index_doc_id = item["id"]
            elif mime == FOLDER_MIME:
                section_folders[name] = item["id"]
                folder_ids_by_path[f"kb/{name}"] = item["id"]

        for section, fid in section_folders.items():
            children = (
                json.loads(
                    self._run(
                        [self.gdrive_bin, "readonly", "ls", fid, "--max", "0", "--json"]
                    )
                )
                or []
            )
            for child in children:
                cmime = child.get("mimeType", "")
                cname = child.get("name", "")
                if cmime == FOLDER_MIME:
                    folder_ids_by_path[f"kb/{section}/{cname}"] = child["id"]
                    sub_items = (
                        json.loads(
                            self._run(
                                [
                                    self.gdrive_bin,
                                    "readonly",
                                    "ls",
                                    child["id"],
                                    "--max",
                                    "0",
                                    "--json",
                                ]
                            )
                        )
                        or []
                    )
                    for sub in sub_items:
                        if sub.get("mimeType") == DOC_MIME:
                            docs_by_section[section].append(
                                {
                                    "id": sub["id"],
                                    "name": sub["name"],
                                    "category": cname,
                                    "url": f"https://docs.google.com/document/d/{sub['id']}/edit",
                                }
                            )
                elif cmime == DOC_MIME:
                    docs_by_section[section].append(
                        {
                            "id": child["id"],
                            "name": cname,
                            "category": None,
                            "url": f"https://docs.google.com/document/d/{child['id']}/edit",
                        }
                    )

        return kb_folder_id, index_doc_id, dict(docs_by_section), folder_ids_by_path

    def ensure_folder(
        self,
        kb_folder_id: str,
        rel_parts: tuple[str, ...],
        folder_cache: dict[str, str],
    ) -> str:
        folder_cache.setdefault("kb", kb_folder_id)
        parent_id = kb_folder_id
        cur_path = "kb"
        for part in rel_parts:
            cur_path = f"{cur_path}/{part}"
            if cur_path in folder_cache:
                parent_id = folder_cache[cur_path]
                continue
            # Double-check Drive before creating
            children = (
                json.loads(
                    self._run(
                        [self.gdrive_bin, "readonly", "ls", parent_id, "--max", "0", "--json"]
                    )
                )
                or []
            )
            existing = next(
                (c["id"] for c in children if c.get("mimeType") == FOLDER_MIME and c.get("name") == part),
                None,
            )
            if existing:
                folder_cache[cur_path] = existing
                parent_id = existing
            else:
                out = self._run(
                    [
                        self.gdrive_bin,
                        "mutate",
                        "mkdir",
                        part,
                        "--parent",
                        parent_id,
                        "--json",
                    ]
                )
                new_id = _extract_id_from_cli_output(out)
                folder_cache[cur_path] = new_id
                parent_id = new_id
        return parent_id

    def pull_doc_markdown(self, doc_id: str) -> str:
        with tempfile.NamedTemporaryFile(suffix=".md", delete=False) as tmp:
            tmp_path = tmp.name
        try:
            self._run([self.gdocs_bin, "readonly", "pull", doc_id, tmp_path])
            return Path(tmp_path).read_text(encoding="utf-8")
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def create_doc_from_markdown(self, title: str, markdown: str, folder_id: str) -> str:
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tmp:
            tmp.write(markdown)
            tmp_path = tmp.name
        try:
            out = self._run(
                [
                    self.gdocs_bin,
                    "mutate",
                    "import-md",
                    tmp_path,
                    "--title",
                    title,
                    "--folder",
                    folder_id,
                    "--json",
                ]
            )
            return _extract_id_from_cli_output(out)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def update_doc_markdown(self, doc_id: str, markdown: str) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", delete=False) as tmp:
            tmp.write(markdown)
            tmp_path = tmp.name
        try:
            self._run(
                [
                    self.gdocs_bin,
                    "mutate",
                    "sync",
                    doc_id,
                    tmp_path,
                    "--prefer-local",
                    "--save-base=false",
                ]
            )
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)


def run_google_oauth_flow(credentials_path: Path, token_path: Path) -> Path:
    """Run local desktop OAuth2 flow and persist refreshable token.json."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not credentials_path.exists():
        raise FileNotFoundError(
            f"OAuth desktop client file not found at {credentials_path}. "
            "Download it from Google Cloud Console -> APIs & Services -> Credentials "
            "(Desktop app OAuth 2.0 Client ID)."
        )
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), DRIVE_SCOPES)
    creds = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    return token_path


class GoogleApiDriveBackend:
    """Pure-Python Google Drive API v3 backend (zero CLI subprocess dependencies)."""

    backend_name = "api"

    def __init__(self, credentials_path: Path, token_path: Path) -> None:
        self.credentials_path = credentials_path
        self.token_path = token_path
        self._service: Any = None

    def _get_service(self) -> Any:
        if self._service is not None:
            return self._service

        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        creds = None
        if self.token_path.exists():
            creds = Credentials.from_authorized_user_file(str(self.token_path), DRIVE_SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
                self.token_path.write_text(creds.to_json(), encoding="utf-8")
            else:
                raise RuntimeError(
                    f"Google API OAuth token missing or invalid at {self.token_path}. "
                    "Run `kb-agent auth-google` once to sign in."
                )

        self._service = build("drive", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def _list_children(self, parent_id: str) -> list[dict[str, Any]]:
        svc = self._get_service()
        results: list[dict[str, Any]] = []
        page_token: str | None = None
        q = f"'{parent_id}' in parents and trashed = false"
        while True:
            resp = (
                svc.files()
                .list(
                    q=q,
                    spaces="drive",
                    fields="nextPageToken, files(id, name, mimeType)",
                    pageSize=1000,
                    pageToken=page_token,
                )
                .execute()
            )
            results.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return results

    def discover_kb_tree(
        self, kb_folder_id: str | None = None
    ) -> tuple[str, str | None, dict[str, list[dict[str, Any]]], dict[str, str]]:
        svc = self._get_service()
        if not kb_folder_id:
            resp = (
                svc.files()
                .list(
                    q=f"name = 'kb' and mimeType = '{FOLDER_MIME}' and trashed = false",
                    spaces="drive",
                    fields="files(id, name)",
                    pageSize=10,
                )
                .execute()
            )
            files = resp.get("files", [])
            if not files:
                raise RuntimeError("Could not find 'kb' folder in Google Drive.")
            kb_folder_id = files[0]["id"]

        root_items = self._list_children(kb_folder_id)
        index_doc_id: str | None = None
        docs_by_section: dict[str, list[dict[str, Any]]] = defaultdict(list)
        folder_ids_by_path: dict[str, str] = {"kb": kb_folder_id}
        section_folders: dict[str, str] = {}

        for item in root_items:
            name = item.get("name", "")
            mime = item.get("mimeType", "")
            if name == "index" and mime == DOC_MIME:
                index_doc_id = item["id"]
            elif mime == FOLDER_MIME:
                section_folders[name] = item["id"]
                folder_ids_by_path[f"kb/{name}"] = item["id"]

        for section, fid in section_folders.items():
            for child in self._list_children(fid):
                cmime = child.get("mimeType", "")
                cname = child.get("name", "")
                if cmime == FOLDER_MIME:
                    folder_ids_by_path[f"kb/{section}/{cname}"] = child["id"]
                    for sub in self._list_children(child["id"]):
                        if sub.get("mimeType") == DOC_MIME:
                            docs_by_section[section].append(
                                {
                                    "id": sub["id"],
                                    "name": sub["name"],
                                    "category": cname,
                                    "url": f"https://docs.google.com/document/d/{sub['id']}/edit",
                                }
                            )
                elif cmime == DOC_MIME:
                    docs_by_section[section].append(
                        {
                            "id": child["id"],
                            "name": cname,
                            "category": None,
                            "url": f"https://docs.google.com/document/d/{child['id']}/edit",
                        }
                    )

        return kb_folder_id, index_doc_id, dict(docs_by_section), folder_ids_by_path

    def ensure_folder(
        self,
        kb_folder_id: str,
        rel_parts: tuple[str, ...],
        folder_cache: dict[str, str],
    ) -> str:
        svc = self._get_service()
        folder_cache.setdefault("kb", kb_folder_id)
        parent_id = kb_folder_id
        cur_path = "kb"
        for part in rel_parts:
            cur_path = f"{cur_path}/{part}"
            if cur_path in folder_cache:
                parent_id = folder_cache[cur_path]
                continue
            existing = next(
                (
                    c["id"]
                    for c in self._list_children(parent_id)
                    if c.get("mimeType") == FOLDER_MIME and c.get("name") == part
                ),
                None,
            )
            if existing:
                folder_cache[cur_path] = existing
                parent_id = existing
            else:
                created = (
                    svc.files()
                    .create(
                        body={"name": part, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                        fields="id",
                    )
                    .execute()
                )
                folder_cache[cur_path] = created["id"]
                parent_id = created["id"]
        return parent_id

    def pull_doc_markdown(self, doc_id: str) -> str:
        svc = self._get_service()
        data = svc.files().export(fileId=doc_id, mimeType="text/markdown").execute()
        return data.decode("utf-8") if isinstance(data, bytes) else str(data)

    def create_doc_from_markdown(self, title: str, markdown: str, folder_id: str) -> str:
        from googleapiclient.http import MediaInMemoryUpload

        svc = self._get_service()
        if is_rtl_markdown(markdown):
            payload = markdown_to_rtl_html(markdown).encode("utf-8")
            media = MediaInMemoryUpload(payload, mimetype="text/html", resumable=False)
        else:
            media = MediaInMemoryUpload(
                markdown.encode("utf-8"), mimetype="text/markdown", resumable=False
            )
        created = (
            svc.files()
            .create(
                body={"name": title, "mimeType": DOC_MIME, "parents": [folder_id]},
                media_body=media,
                fields="id",
            )
            .execute()
        )
        return str(created["id"])

    def update_doc_markdown(self, doc_id: str, markdown: str, *, rtl: bool = False) -> None:
        from googleapiclient.http import MediaInMemoryUpload

        svc = self._get_service()
        if rtl:
            payload = markdown_to_rtl_html(markdown).encode("utf-8")
            media = MediaInMemoryUpload(payload, mimetype="text/html", resumable=False)
        else:
            media = MediaInMemoryUpload(
                markdown.encode("utf-8"), mimetype="text/markdown", resumable=False
            )
        svc.files().update(fileId=doc_id, media_body=media).execute()


def _binary_available(bin_path: str) -> bool:
    if shutil.which(bin_path):
        return True
    p = Path(bin_path).expanduser()
    return p.exists() and os.access(p, os.X_OK)


def create_drive_backend(settings: Settings) -> DriveBackend:
    """Resolve the best available Drive backend according to Settings.backend."""
    has_cli = _binary_available(settings.gdrive_bin) and _binary_available(settings.gdocs_bin)
    has_api_token = settings.google_token_path.exists()

    if settings.backend == "cli":
        if not has_cli:
            raise RuntimeError(
                f"CLI backend requested, but `{settings.gdrive_bin}` and/or `{settings.gdocs_bin}` "
                "were not found on PATH."
            )
        return CliDriveBackend(settings.gdrive_bin, settings.gdocs_bin)

    if settings.backend == "api":
        return GoogleApiDriveBackend(
            settings.google_credentials_path, settings.google_token_path
        )

    # Auto mode: prefer direct API if token.json is configured, else fall back to CLI if available
    if has_api_token:
        return GoogleApiDriveBackend(
            settings.google_credentials_path, settings.google_token_path
        )
    if has_cli:
        return CliDriveBackend(settings.gdrive_bin, settings.gdocs_bin)

    raise RuntimeError(
        "No Google Drive backend is ready.\n"
        "Option 1 (Standalone Google API): Place OAuth desktop credentials at "
        f"{settings.google_credentials_path} and run `kb-agent auth-google`.\n"
        "Option 2 (gdrive/gdocs CLI): Put `gdrive` and `gdocs` on PATH (or run inside Antigravity)."
    )
