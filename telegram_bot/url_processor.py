"""URL content extraction for web pages, YouTube, and TikTok."""

import re
import logging
import asyncio
import json

logger = logging.getLogger(__name__)

URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")

YOUTUBE_PATTERN = re.compile(
    r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)([\w-]+)"
)
TIKTOK_PATTERN = re.compile(
    r"tiktok\.com/(?:.*?/video/\d+|t/\w+|@[\w.]+(?:/video/\d+)?)|v[mt]\.tiktok\.com/\w+"
)
# Short TikTok domains that need redirect resolution
_TIKTOK_SHORT_DOMAINS = ("vm.tiktok.com", "vt.tiktok.com", "tiktok.com/t/")


def detect_urls(text: str) -> list[str]:
    """Extract all URLs from text."""
    return URL_PATTERN.findall(text)


def classify_url(url: str) -> str:
    """Classify URL type: youtube, tiktok, or web."""
    if YOUTUBE_PATTERN.search(url):
        return "youtube"
    if TIKTOK_PATTERN.search(url):
        return "tiktok"
    return "web"


def _resolve_redirect(url: str) -> str:
    """Follow redirects to get the final URL (for short links like vm.tiktok.com)."""
    import urllib.request
    try:
        req = urllib.request.Request(url, method="HEAD")
        req.add_header("User-Agent", "Mozilla/5.0")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.url
    except Exception:
        try:
            req = urllib.request.Request(url, method="GET")
            req.add_header("User-Agent", "Mozilla/5.0")
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.url
        except Exception:
            pass
    return url


async def extract_url_content(url: str) -> dict | None:
    """Extract content from URL. Returns dict with title, text, url, type."""
    # Resolve short TikTok URLs (vm., vt., /t/) to full URL
    if any(domain in url for domain in _TIKTOK_SHORT_DOMAINS):
        logger.info("Resolving short TikTok URL: %s", url)
        resolved = await asyncio.to_thread(_resolve_redirect, url)
        logger.info("Resolved to: %s", resolved)
        if resolved != url:
            url = resolved

    url_type = classify_url(url)
    logger.info("URL classified as: %s -> %s", url_type, url)

    if url_type in ("youtube", "tiktok"):
        return await _extract_video_info(url, url_type)
    else:
        return await _extract_web_page(url)


async def _extract_video_info(url: str, url_type: str) -> dict | None:
    """Extract video info and subtitles via yt-dlp."""
    try:
        result = await asyncio.to_thread(_run_ytdlp, url)
        if result:
            result["url_type"] = url_type
        return result
    except Exception as e:
        logger.error("yt-dlp failed for %s: %s", url, e)
        return None


def _run_ytdlp(url: str) -> dict | None:
    """Run yt-dlp to extract video metadata and subtitles."""
    import yt_dlp

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "writesubtitles": True,
        "writeautomaticsub": True,
        "subtitleslangs": ["uk", "en", "ru"],
        "subtitlesformat": "json3",
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return None

            title = info.get("title", "")
            description = info.get("description", "") or ""
            duration = info.get("duration", 0)
            uploader = info.get("uploader", "")
            view_count = info.get("view_count", 0)

            # Try to get subtitles/captions
            subtitles_text = ""
            subs = info.get("subtitles", {}) or {}
            auto_subs = info.get("automatic_captions", {}) or {}

            # Priority: manual subs > auto subs, uk > en > ru
            for lang in ["uk", "en", "ru"]:
                sub_list = subs.get(lang) or auto_subs.get(lang)
                if sub_list:
                    # Find json3 format or first available
                    for sub in sub_list:
                        if sub.get("ext") == "json3":
                            subtitles_text = _fetch_subtitle_text(sub.get("url", ""), sub.get("data"))
                            break
                    if not subtitles_text and sub_list:
                        subtitles_text = _fetch_subtitle_text(sub_list[0].get("url", ""), sub_list[0].get("data"))
                    if subtitles_text:
                        break

            # Build text content
            parts = [f"Title: {title}"]
            if uploader:
                parts.append(f"Author: {uploader}")
            if duration:
                mins = duration // 60
                secs = duration % 60
                parts.append(f"Duration: {mins}:{secs:02d}")
            if view_count:
                parts.append(f"Views: {view_count:,}")
            parts.append(f"URL: {url}")

            if description:
                # Truncate long descriptions
                desc = description[:3000]
                if len(description) > 3000:
                    desc += "\n[...truncated]"
                parts.append(f"\nDescription:\n{desc}")

            if subtitles_text:
                # Truncate long subtitles
                subs_text = subtitles_text[:15000]
                if len(subtitles_text) > 15000:
                    subs_text += "\n[...truncated]"
                parts.append(f"\nTranscript:\n{subs_text}")

            return {
                "title": title,
                "text": "\n".join(parts),
                "url": url,
                "has_transcript": bool(subtitles_text),
            }

    except Exception as e:
        logger.error("yt-dlp extraction error: %s", e)
        return None


def _fetch_subtitle_text(url: str = "", data=None) -> str:
    """Extract plain text from subtitle data."""
    if data:
        # json3 format inline
        try:
            if isinstance(data, str):
                data = json.loads(data)
            events = data.get("events", [])
            texts = []
            for event in events:
                segs = event.get("segs", [])
                for seg in segs:
                    t = seg.get("utf8", "").strip()
                    if t and t != "\n":
                        texts.append(t)
            return " ".join(texts)
        except Exception:
            pass

    if url:
        try:
            import urllib.request
            with urllib.request.urlopen(url, timeout=10) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
                events = raw.get("events", [])
                texts = []
                for event in events:
                    segs = event.get("segs", [])
                    for seg in segs:
                        t = seg.get("utf8", "").strip()
                        if t and t != "\n":
                            texts.append(t)
                return " ".join(texts)
        except Exception:
            pass

    return ""


async def _extract_web_page(url: str) -> dict | None:
    """Extract article text from a web page via trafilatura."""
    try:
        result = await asyncio.to_thread(_run_trafilatura, url)
        if result:
            result["url_type"] = "web"
        return result
    except Exception as e:
        logger.error("Web extraction failed for %s: %s", url, e)
        return None


def _run_trafilatura(url: str) -> dict | None:
    """Run trafilatura to extract article content."""
    import trafilatura

    downloaded = trafilatura.fetch_url(url)
    if not downloaded:
        return None

    text = trafilatura.extract(
        downloaded,
        include_comments=False,
        include_tables=True,
        output_format="txt",
    )
    if not text:
        return None

    metadata = trafilatura.extract(
        downloaded,
        include_comments=False,
        output_format="xmltei",
        with_metadata=True,
    )

    # Get title from metadata or page
    title = ""
    if metadata:
        import re
        title_match = re.search(r"<title[^>]*>([^<]+)</title>", metadata)
        if title_match:
            title = title_match.group(1)

    if not title:
        # Fallback: first line of text
        title = text.split("\n")[0][:100]

    # Truncate very long articles
    if len(text) > 30000:
        text = text[:30000] + "\n\n[...truncated]"

    return {
        "title": title,
        "text": f"URL: {url}\nTitle: {title}\n\nContent:\n{text}",
        "url": url,
    }
