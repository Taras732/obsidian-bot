#!/usr/bin/env python3
"""Backfill: re-extract real transcripts for telegram video notes and rewrite
their bodies with substantive content.

Runs inside the obsidian-bot container (reuses telegram_bot.* + Whisper on
localhost:2022 + ANTHROPIC key from env). Idempotent: skips notes already
marked `reprocessed:` unless --force. Never deletes; overwrites body in place
(git history is the safety net).

Usage (inside container):
  python3 backfill.py --type tiktok --limit 5 --dry-run
  python3 backfill.py --type tiktok
  python3 backfill.py --type all
"""

import os
import re
import sys
import json
import time
import asyncio
import argparse
import logging
from datetime import date

sys.path.insert(0, "/app")
from telegram_bot.url_processor import extract_url_content  # noqa: E402
from telegram_bot.processing import (  # noqa: E402
    build_content_from_text,
    classify_content,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("backfill")
# yt-dlp / httpx are noisy — quiet them
for noisy in ("httpx", "anthropic", "yt_dlp"):
    logging.getLogger(noisy).setLevel(logging.WARNING)

VAULT = os.environ.get("VAULT_PATH", "/home/bot/vault")
SCAN_DIRS = ["30_Resources", "00_Inbox", "20_Areas", "10_Projects"]
FM_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)$", re.S)
URL_IN_FM = re.compile(r'original_filename:\s*"?(https?://[^"\s]+)"?')
TIKTOK_RE = re.compile(r"tiktok\.com|v[mt]\.tiktok\.com", re.I)
YOUTUBE_RE = re.compile(r"youtube\.com|youtu\.be", re.I)
TODAY = date.today().isoformat()


def iter_notes():
    for d in SCAN_DIRS:
        base = os.path.join(VAULT, d)
        for root, _, files in os.walk(base):
            for fn in files:
                if fn.endswith(".md"):
                    yield os.path.join(root, fn)


def parse_note(path):
    with open(path, encoding="utf-8") as f:
        content = f.read()
    m = FM_RE.match(content)
    if not m:
        return None
    fm, body = m.group(1), m.group(2)
    if "telegram" not in fm:
        return None
    um = URL_IN_FM.search(fm)
    if not um:
        return None
    url = um.group(1)
    if TIKTOK_RE.search(url):
        kind = "tiktok"
    elif YOUTUBE_RE.search(url):
        kind = "youtube"
    else:
        return None
    reprocessed = "reprocessed:" in fm
    return {"path": path, "fm": fm, "body": body, "url": url,
            "kind": kind, "reprocessed": reprocessed}


def update_frontmatter(fm, src):
    lines = [ln for ln in fm.split("\n")
             if not ln.startswith(("reprocessed:", "transcript_source:"))]
    out = []
    for ln in lines:
        if ln.startswith("status:"):
            out.append("status: reprocessed")
        else:
            out.append(ln)
    if not any(l.startswith("status:") for l in out):
        out.append("status: reprocessed")
    out.append(f"reprocessed: {TODAY}")
    out.append(f"transcript_source: {src}")
    return "\n".join(out)


async def extract_with_retry(url, tries=3):
    for i in range(tries):
        try:
            r = await asyncio.wait_for(extract_url_content(url), timeout=300)
            if r:
                return r
        except Exception as e:
            log.warning("extract attempt %d/%d failed for %s: %s", i + 1, tries, url, e)
        await asyncio.sleep(3)
    return None


async def process(note, dry_run):
    url = note["url"]
    r = await extract_with_retry(url)
    if not r:
        return "extract_failed", None
    src = r.get("transcript_source") or ("subtitles" if r.get("has_transcript") else "")
    if not r.get("has_transcript"):
        return "no_transcript", None
    try:
        parts = build_content_from_text(r["text"], r.get("title", note["url"]))
        result = await classify_content(parts)
    except Exception as e:
        log.warning("classify failed for %s: %s", url, e)
        return "classify_failed", None
    md = (result.get("markdown_content") or "").strip()
    if not md:
        return "empty_md", None
    title = result.get("title") or r.get("title") or "Нотатка"
    if dry_run:
        return "would_write", {"src": src, "title": title, "chars": len(md)}
    new_fm = update_frontmatter(note["fm"], src)
    # classify sometimes emits its own H1 — avoid a duplicate title.
    body_md = md if md.lstrip().startswith("# ") else f"# {title}\n\n{md}"
    new_content = f"---\n{new_fm}\n---\n\n{body_md}\n"
    with open(note["path"], "w", encoding="utf-8") as f:
        f.write(new_content)
    return "written", {"src": src, "title": title, "chars": len(md)}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", choices=["tiktok", "youtube", "all"], default="tiktok")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    notes = [n for n in (parse_note(p) for p in iter_notes()) if n]
    if args.type != "all":
        notes = [n for n in notes if n["kind"] == args.type]
    if not args.force:
        notes = [n for n in notes if not n["reprocessed"]]
    # tiktok first (biggest value gap), then youtube
    notes.sort(key=lambda n: 0 if n["kind"] == "tiktok" else 1)
    if args.limit:
        notes = notes[:args.limit]

    log.info("Candidates: %d (type=%s force=%s dry_run=%s)",
             len(notes), args.type, args.force, args.dry_run)

    report = {"date": TODAY, "total": len(notes), "results": []}
    counts = {}
    for i, n in enumerate(notes, 1):
        rel = os.path.relpath(n["path"], VAULT)
        log.info("[%d/%d] %s | %s", i, len(notes), n["kind"], rel)
        status, info = await process(n, args.dry_run)
        counts[status] = counts.get(status, 0) + 1
        report["results"].append({"file": rel, "url": n["url"],
                                  "kind": n["kind"], "status": status, "info": info})
        log.info("    -> %s %s", status, info or "")
        await asyncio.sleep(1)  # be gentle on TikTok + API

    report["counts"] = counts
    out = "/tmp/backfill_report.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    log.info("DONE. counts=%s  report=%s", counts, out)


if __name__ == "__main__":
    asyncio.run(main())
