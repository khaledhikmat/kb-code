# `kb-agent` — Bilingual Knowledge Base Sync & Static Viewer

Deterministic Python pipeline + bounded **Google Antigravity SDK** workers for incrementally syncing plain-text knowledge base notes (`assets/`) into categorized native Google Docs under Google Drive `kb/` + `kb/index`, and publishing a searchable bilingual (Arabic RTL / English LTR) static HTML viewer (`site-public/`).

## Architecture (3-Repo Split)

Designed to cleanly separate private notes, public automation code, and the published static site:

```text
<workspace>/
├── assets/        # Private repo: 10 .txt input files + .kb_sync_state.json
├── code/          # This repo (public): kb-agent + viewer + tests
│   ├── pyproject.toml
│   ├── src/kb_agent/
│   ├── viewer/
│   ├── tests/
│   ├── .env       # Local-only secrets & path pointers (gitignored)
│   └── .local/    # Local derived cache & full local HTML build (gitignored)
└── site-public/   # Public GitHub Pages repo (published static HTML viewer)
```

### Design Principles
- **Deterministic Python owns the spine (`parser.py`, `diff.py`, `fetch.py`, `render.py`, `index.py`, `pipeline.py`):** parsing, deduplication, Drive tree discovery, Markdown/RTL-HTML rendering, safe `kb/index` updates (never drops existing doc IDs), and state caching are 100% deterministic and unit-tested.
- **Bounded Google Antigravity SDK workers (`workers.py`):** `LocalAgentConfig` agents with Pydantic `response_schema`, `BudgetConfig` limits, least-privilege `policies`, audit `hooks`, multimodal `Document.from_file` PDF reading, and `READ_URL_CONTENT` / `SEARCH_WEB` article fallbacks.
- **Native Arabic RTL Typography (`render.py`):** Arabic documents are uploaded via Google Drive API as native RTL HTML using **`Amiri`** for titles/headings and **`Noto Naskh Arabic`** for body text and tables. Poetry and sayings bodies are preserved verbatim.
- **Pluggable Drive Backends (`drive.py`):** Direct Google Drive API v3 (`--backend api`, recommended) or `gdrive`/`gdocs` CLI (`--backend cli`).

## Setup

### 1. Install Dependencies (`uv`)
```bash
uv sync --extra dev
```

*(System binaries for PDFs: `brew install poppler` on macOS for `pdftotext` / `pdfinfo`. `yt-dlp` is installed inside `.venv` automatically.)*

### 2. Configure `.env` & Pointers
```bash
cp .env.example .env
```
Edit `.env` to set:
- `GEMINI_API_KEY` (from [Google AI Studio](https://aistudio.google.com/app/api-keys)), or Vertex AI (`KB_USE_VERTEX=1`).
- `KB_ASSETS_DIR` — path to your `assets/` folder containing `.txt` files.
- `KB_PUBLIC_SITE_DIR` — path to your `site-public/` git repository.
- Optional: `KB_LOCAL_SITE_DIR`, `KB_CACHE_DIR`, `KB_SITE_TITLE`.

Optionally copy `viewer/publish_config.example.json` to `viewer/publish_config.json` (gitignored) to customize public site title and `public_exclude_sections`.

### 3. Google Drive API Auth (`--backend api`)
1. In [Google Cloud Console](https://console.cloud.google.com/), enable **Google Drive API**.
2. Under **Google Auth Platform → Audience**, add your account as a Test user (or publish the app).
3. Under **Clients**, create an **OAuth 2.0 Client ID (Desktop app)** and save the JSON to `./credentials.json` (gitignored).
4. Run the one-time OAuth flow:
   ```bash
   .venv/bin/kb-agent auth-google
   ```

## Commands

```bash
# Verify SDK, credentials, pointers, Drive backend, and helper binaries
.venv/bin/kb-agent doctor

# Read-only diff against Google Drive & kb/index
.venv/bin/kb-agent diff
.venv/bin/kb-agent diff --json

# Dry-run sync (runs AI summarization & previews kb/index diff; writes NOTHING to Drive)
.venv/bin/kb-agent sync --dry-run

# Live incremental sync
.venv/bin/kb-agent sync

# Watch all 10 .txt files in KB_ASSETS_DIR and auto-sync on save
.venv/bin/kb-agent watch --debounce 3

# Rebuild local viewer, preview public site diff, or push site-public/ to GitHub Pages
.venv/bin/kb-agent publish --local-only
.venv/bin/kb-agent publish --dry-run
.venv/bin/kb-agent publish --push

# Local HTTP preview server
.venv/bin/python viewer/build_site.py --serve

# Run test suite
.venv/bin/pytest tests -v
```

## Supported Input Files (in `assets/`)

| File | Drive Path | Format |
| --- | --- | --- |
| `youtube-urls.txt` | `kb/youtube/{category}/` | One YouTube URL per line |
| `pdf-files.txt` | `kb/pdfs/{category}/` | One local PDF path or URL per line |
| `article-urls.txt` | `kb/articles/{category}/` | One article URL per line |
| `thoughts_ar.txt` / `thoughts_en.txt` | `kb/thoughts_{lang}/{category}/` | Timestamp line (`YYYY-MM-DD HH:MM` or `Mon D, YYYY at H:MM AM/PM`) + text |
| `poetry_ar.txt` | `kb/poetry_ar/` | Timestamp line (`YYYY-MM-DD HH:MM` or `Mon D, YYYY at H:MM AM/PM`) + verbatim poem |
| `words_ar.txt` / `words_en.txt` | `kb/words_{lang}/` | One word or phrase per line |
| `sayings_ar.txt` / `sayings_en.txt` | `kb/sayings_{lang}/` | `====`-separated blocks with optional `Author:` header |

Categories: `concepts`, `strategy`, `history`, `general`.

## Maintenance

```bash
# Upgrade yt-dlp when YouTube changes player APIs
uv sync --extra dev --upgrade-package yt-dlp

# Upgrade google-antigravity SDK
uv sync --extra dev --upgrade-package google-antigravity
```
