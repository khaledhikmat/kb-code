"""Deterministic diff engine comparing local KB files against Google Drive and kb/index."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .drive import DriveBackend
from .index import load_state
from .models import INPUT_FILES
from .parser import (
    SUSPECTED_WORD_PLACEHOLDERS,
    canonicalize_timestamp,
    canonicalize_url,
    extract_youtube_id,
    normalize_arabic_tokens,
    normalize_spaces,
    parse_index_markdown,
    parse_line_list,
    parse_sayings_file,
    parse_timestamped_file,
)


def match_sayings(
    local_entries: list[dict[str, Any]],
    index_entries: list[dict[str, Any]],
    state_hashes: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    matched: list[dict[str, Any]] = []
    new_items: list[dict[str, Any]] = []
    review_items: list[dict[str, Any]] = []
    used_idx_ids: set[str] = set()

    idx_by_author: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ie in index_entries:
        key = normalize_spaces(ie.get("author", "Unknown")).lower()
        idx_by_author[key].append(ie)

    unmatched_local: list[dict[str, Any]] = []
    for loc in local_entries:
        if loc["hash"] in state_hashes:
            doc_id = state_hashes[loc["hash"]].get("doc_id")
            if doc_id:
                used_idx_ids.add(doc_id)
            matched.append({"local": loc, "match_type": "state_hash", "doc_id": doc_id})
        else:
            unmatched_local.append(loc)

    for loc in unmatched_local:
        akey = normalize_spaces(loc["author"]).lower()
        candidates = [c for c in idx_by_author.get(akey, []) if c["doc_id"] not in used_idx_ids]

        if not candidates:
            loc_auth_tokens = normalize_arabic_tokens(loc["author"])
            for ie in index_entries:
                if ie["doc_id"] in used_idx_ids:
                    continue
                ie_auth_tokens = normalize_arabic_tokens(ie.get("author", ""))
                if loc_auth_tokens and ie_auth_tokens:
                    overlap = len(loc_auth_tokens & ie_auth_tokens) / max(
                        len(loc_auth_tokens), len(ie_auth_tokens)
                    )
                    if overlap >= 0.5:
                        candidates.append(ie)

        if not candidates:
            new_items.append(loc)
            continue

        loc_tokens = normalize_arabic_tokens(loc["text"])
        best_score = -1.0
        best_cand = None
        for cand in candidates:
            title_tokens = normalize_arabic_tokens(cand["title"])
            score = len(loc_tokens & title_tokens) / len(title_tokens) if title_tokens else 0.0
            if score > best_score:
                best_score = score
                best_cand = cand

        same_author_remaining_local = sum(
            1 for x in unmatched_local if normalize_spaces(x["author"]).lower() == akey
        )
        same_author_total_idx = len(idx_by_author.get(akey, []))

        if best_cand and (
            best_score >= 0.34
            or (len(candidates) == 1 and same_author_remaining_local <= same_author_total_idx)
        ):
            used_idx_ids.add(best_cand["doc_id"])
            matched.append(
                {
                    "local": loc,
                    "match_type": "author_title" if best_score >= 0.34 else "author_count",
                    "score": round(best_score, 2),
                    "doc_id": best_cand["doc_id"],
                    "title": best_cand["title"],
                }
            )
        elif best_cand and same_author_remaining_local <= len(candidates):
            used_idx_ids.add(best_cand["doc_id"])
            matched.append(
                {
                    "local": loc,
                    "match_type": "author_bucket_paraphrased",
                    "score": round(best_score, 2),
                    "doc_id": best_cand["doc_id"],
                    "title": best_cand["title"],
                }
            )
        else:
            new_items.append(loc)

    return matched, new_items, review_items


def match_timestamped(
    local_entries: list[dict[str, Any]],
    index_entries: list[dict[str, Any]],
    state_hashes: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    matched: list[dict[str, Any]] = []
    new_items: list[dict[str, Any]] = []
    review_items: list[dict[str, Any]] = []

    used_idx_ids: set[str] = set()
    idx_by_ts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ie in index_entries:
        ts = canonicalize_timestamp(ie.get("timestamp", ""))
        if ts:
            idx_by_ts[ts].append(ie)

    for loc in local_entries:
        if loc["hash"] in state_hashes:
            doc_id = state_hashes[loc["hash"]].get("doc_id")
            if doc_id:
                used_idx_ids.add(doc_id)
            matched.append({"local": loc, "match_type": "state_hash", "doc_id": doc_id})
            continue

        ts = canonicalize_timestamp(loc["timestamp"])
        candidates = [c for c in idx_by_ts.get(ts, []) if c["doc_id"] not in used_idx_ids]
        if not candidates:
            new_items.append(loc)
            continue

        loc_tokens = normalize_arabic_tokens(loc["text"])
        best_cand = max(
            candidates,
            key=lambda c: len(loc_tokens & normalize_arabic_tokens(c["title"]))
            / max(1, len(normalize_arabic_tokens(c["title"]))),
        )
        used_idx_ids.add(best_cand["doc_id"])
        matched.append(
            {
                "local": loc,
                "match_type": "timestamp",
                "doc_id": best_cand["doc_id"],
                "title": best_cand["title"],
            }
        )

    return matched, new_items, review_items


def compute_diff(
    kb_dir: Path,
    drive: DriveBackend,
    kb_folder_id: str | None = None,
    index_file: Path | None = None,
) -> dict[str, Any]:
    """Compare local KB files against live Drive tree + kb/index."""
    kb_folder_id, index_doc_id, drive_docs_by_section, folder_ids = drive.discover_kb_tree(
        kb_folder_id
    )
    if index_file:
        index_md = index_file.read_text(encoding="utf-8")
    else:
        if not index_doc_id:
            raise RuntimeError("Could not find 'index' Google Doc inside 'kb' folder.")
        index_md = drive.pull_doc_markdown(index_doc_id)

    index_data = parse_index_markdown(index_md)
    state = load_state(kb_dir)
    state_hashes = state.get("entries", {})

    report: dict[str, Any] = {
        "kb_dir": str(kb_dir),
        "backend": drive.backend_name,
        "kb_folder_id": kb_folder_id,
        "index_doc_id": index_doc_id,
        "index_url": f"https://docs.google.com/document/d/{index_doc_id}/edit"
        if index_doc_id
        else None,
        "folder_ids": folder_ids,
        "index_markdown": index_md,
        "index_health": {
            "last_updated": index_data["last_updated"],
            "declared_total": index_data["declared_total"],
            "actual_indexed_links": index_data["actual_total"],
            "drive_total_docs": sum(len(v) for v in drive_docs_by_section.values()),
            "unindexed_drive_docs": [],
        },
        "sections": {},
    }

    all_indexed_ids = index_data["all_doc_ids"]
    for sec, docs in sorted(drive_docs_by_section.items()):
        for doc in docs:
            if doc["id"] not in all_indexed_ids:
                report["index_health"]["unindexed_drive_docs"].append(
                    {
                        "section": sec,
                        "category": doc.get("category"),
                        "name": doc["name"],
                        "doc_id": doc["id"],
                        "url": doc["url"],
                    }
                )

    # 1. YouTube
    yt_lines = parse_line_list(kb_dir / INPUT_FILES["youtube"])
    idx_yt_ids = {
        e["video_id"]: e
        for e in index_data["entries_by_section"].get("youtube", [])
        if e.get("video_id")
    }
    yt_matched, yt_new, yt_review = [], [], []
    seen_yt: set[str] = set()
    for url in yt_lines:
        vid = extract_youtube_id(url)
        if not vid:
            yt_review.append({"url": url, "reason": "Could not extract YouTube video ID"})
            continue
        if vid in seen_yt:
            continue
        seen_yt.add(vid)
        if vid in idx_yt_ids:
            yt_matched.append({"url": url, "video_id": vid, "doc_id": idx_yt_ids[vid]["doc_id"]})
        else:
            yt_new.append({"url": url, "video_id": vid})
    report["sections"]["youtube"] = {
        "local_count": len(yt_lines),
        "matched_count": len(yt_matched),
        "new": yt_new,
        "needs_review": yt_review,
    }

    # 2. PDFs
    pdf_lines = parse_line_list(kb_dir / INPUT_FILES["pdfs"])
    idx_pdf_titles = {
        e["title"].lower(): e for e in index_data["entries_by_section"].get("pdfs", [])
    }
    drive_pdf_names = {d["name"].lower(): d for d in drive_docs_by_section.get("pdfs", [])}
    pdf_matched, pdf_new, pdf_review, pdf_unindexed = [], [], [], []
    for entry in pdf_lines:
        is_url = entry.startswith("http://") or entry.startswith("https://")
        if is_url:
            title_guess = Path(urlparse(entry).path).stem or entry
            exists_locally = None
            resolved_path = None
        else:
            p = Path(entry).expanduser()
            if not p.is_absolute():
                p = kb_dir / p
            resolved_path = str(p)
            exists_locally = p.exists()
            title_guess = p.stem

        key = title_guess.lower()
        if key in idx_pdf_titles:
            pdf_matched.append({"entry": entry, "doc_id": idx_pdf_titles[key]["doc_id"]})
        elif key in drive_pdf_names:
            pdf_unindexed.append({"entry": entry, "drive_doc": drive_pdf_names[key]})
        elif exists_locally is False:
            pdf_review.append(
                {
                    "entry": entry,
                    "resolved_path": resolved_path,
                    "reason": "Local PDF file not found on disk",
                }
            )
        else:
            pdf_new.append(
                {
                    "entry": entry,
                    "title_guess": title_guess,
                    "resolved_path": resolved_path,
                    "is_url": is_url,
                }
            )
    report["sections"]["pdfs"] = {
        "local_count": len(pdf_lines),
        "matched_count": len(pdf_matched),
        "in_drive_unindexed": pdf_unindexed,
        "new": pdf_new,
        "needs_review": pdf_review,
    }

    # 3. Articles
    art_lines = parse_line_list(kb_dir / INPUT_FILES["articles"])
    idx_art_urls = {
        e["canonical_url"]: e
        for e in index_data["entries_by_section"].get("articles", [])
        if e.get("canonical_url")
    }
    art_matched, art_new = [], []
    seen_art: set[str] = set()
    for url in art_lines:
        canon = canonicalize_url(url)
        if canon in seen_art:
            continue
        seen_art.add(canon)
        if canon in idx_art_urls:
            art_matched.append({"url": url, "doc_id": idx_art_urls[canon]["doc_id"]})
        else:
            art_new.append({"url": url, "canonical_url": canon})
    report["sections"]["articles"] = {
        "local_count": len(art_lines),
        "matched_count": len(art_matched),
        "new": art_new,
        "needs_review": [],
    }

    # 4. Timestamped sections
    for sec in ("thoughts_ar", "thoughts_en", "poetry_ar"):
        local_items = parse_timestamped_file(kb_dir / INPUT_FILES[sec])
        idx_items = index_data["entries_by_section"].get(sec, [])
        m, n, r = match_timestamped(local_items, idx_items, state_hashes)
        report["sections"][sec] = {
            "local_count": len(local_items),
            "matched_count": len(m),
            "new": n,
            "needs_review": r,
        }

    # 5. Words sections
    for sec in ("words_ar", "words_en"):
        local_words = parse_line_list(kb_dir / INPUT_FILES[sec])
        idx_map = {e["title"].lower(): e for e in index_data["entries_by_section"].get(sec, [])}
        drive_map = {d["name"].lower(): d for d in drive_docs_by_section.get(sec, [])}
        w_matched, w_unindexed, w_new, w_review = [], [], [], []
        seen_w: set[str] = set()
        for word in local_words:
            key = word.lower()
            if key in seen_w:
                continue
            seen_w.add(key)
            if key in idx_map:
                w_matched.append({"word": word, "doc_id": idx_map[key]["doc_id"]})
            elif key in drive_map:
                w_unindexed.append({"word": word, "drive_doc": drive_map[key]})
            elif key in SUSPECTED_WORD_PLACEHOLDERS:
                w_review.append(
                    {"word": word, "reason": "Suspected note-export header/placeholder"}
                )
            else:
                w_new.append({"word": word})
        report["sections"][sec] = {
            "local_count": len(local_words),
            "matched_count": len(w_matched),
            "in_drive_unindexed": w_unindexed,
            "new": w_new,
            "needs_review": w_review,
        }

    # 6. Sayings sections
    for sec in ("sayings_ar", "sayings_en"):
        local_sayings = parse_sayings_file(kb_dir / INPUT_FILES[sec])
        idx_items = index_data["entries_by_section"].get(sec, [])
        m, n, r = match_sayings(local_sayings, idx_items, state_hashes)
        report["sections"][sec] = {
            "local_count": len(local_sayings),
            "matched_count": len(m),
            "new": n,
            "needs_review": r,
        }

    return report


def count_diff_totals(report: dict[str, Any]) -> tuple[int, int, int, int]:
    """Return (total_new, total_unindexed_drive, total_review, total_indexed)."""
    total_new = sum(len(s.get("new", [])) for s in report["sections"].values())
    total_review = sum(len(s.get("needs_review", [])) for s in report["sections"].values())
    total_indexed = sum(int(s.get("matched_count", 0)) for s in report["sections"].values())
    total_unindexed = len(report["index_health"].get("unindexed_drive_docs", []))
    return total_new, total_unindexed, total_review, total_indexed


def format_human_diff(report: dict[str, Any]) -> str:
    health = report["index_health"]
    lines = [
        "=== KB Sync Diff Report ===",
        f"Local KB Dir : {report['kb_dir']}",
        f"Drive Backend: {report.get('backend', 'unknown')}",
        f"Drive Index  : {report['index_url']}",
        (
            f"Index Health : declared={health['declared_total']}, "
            f"actual_links={health['actual_indexed_links']}, "
            f"drive_docs={health['drive_total_docs']}, "
            f"unindexed_in_drive={len(health['unindexed_drive_docs'])}"
        ),
        "",
    ]

    for sec, data in report["sections"].items():
        n_new = len(data.get("new", []))
        n_unidx = len(data.get("in_drive_unindexed", []))
        n_rev = len(data.get("needs_review", []))
        lines.append(
            f"- {sec:12s} | local={data['local_count']:3d} | "
            f"indexed={data['matched_count']:3d} | "
            f"in_drive_unindexed={n_unidx:2d} | new={n_new:2d} | review={n_rev:2d}"
        )
        for item in data.get("new", []):
            label = (
                item.get("word")
                or item.get("url")
                or item.get("entry")
                or f"{item.get('timestamp') or item.get('author')}: {item.get('preview', '')}"
            )
            lines.append(f"    [NEW] {label}")
        for item in data.get("needs_review", []):
            label = item.get("word") or item.get("url") or item.get("entry") or str(item)
            lines.append(f"    [REVIEW] {label} ({item.get('reason', '')})")

    total_new, total_unindexed, total_review, _ = count_diff_totals(report)
    lines.append("")
    lines.append(
        f"Summary: {total_new} truly new, {total_unindexed} unindexed in Drive, "
        f"{total_review} flagged for review."
    )
    return "\n".join(lines)
