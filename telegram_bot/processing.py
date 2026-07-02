"""Shared Claude API processing logic for Obsidian Inbox.

Extracted from inbox_processor.py — works with both the file-based
processor and the Telegram bot. Accepts bytes/text instead of file paths.
"""

import io
import json
import re
import asyncio
import base64
import logging

import anthropic
import pdfplumber

from .config import get_config

logger = logging.getLogger(__name__)


class ProcessingError(Exception):
    """Categorized processing failure."""

    def __init__(self, message: str, reason: str = "unknown"):
        super().__init__(message)
        self.reason = reason  # bad_json, rate_limit, max_tokens, network, unknown


CLASSIFY_PROMPT = """You are a knowledge extraction assistant for an Obsidian vault.
Your goal: extract MAXIMUM useful knowledge from content and create rich, actionable notes.

Respond with a JSON object (no markdown fences):

{
  "type": "expense|receipt|document|note|reference|task|unknown",
  "title": "Short descriptive title in Ukrainian",
  "summary": "2-3 sentence summary in Ukrainian",
  "suggested_path": "PARA path relative to vault root (e.g. 30_Resources/Logistics_Knowledge/)",
  "tags": ["tag1", "tag2"],
  "expense_data": null or {"date": "YYYY-MM-DD", "items": [{"description": "...", "amount": 123.45, "currency": "UAH", "category": "food|transport|utilities|entertainment|health|education|other"}]},
  "markdown_content": "Full structured markdown content in Ukrainian — see rules below."
}

markdown_content is the MOST IMPORTANT field. Rules by content type:

FOR VIDEOS (YouTube, TikTok) with transcripts/descriptions:
- Extract ALL specific techniques, methods, exercises, steps mentioned in the video
- List each practice/technique with a detailed description of HOW to do it
- Include specific numbers, durations, frequencies if mentioned
- Quote key phrases from the author
- Add sections: ## Основна інформація, ## Конкретні техніки/методи, ## Покрокові інструкції, ## Ключові висновки
- Metadata (author, views, duration) goes in a small ## Джерело section at the end

FOR ARTICLES/WEB PAGES:
- Extract key arguments, data points, statistics, frameworks
- Include specific examples and case studies
- List actionable recommendations
- Add sections: ## Основні тези, ## Деталі, ## Практичне застосування, ## Ключові висновки

FOR DOCUMENTS/PDFs:
- Extract key points, decisions, terms, obligations
- Include tables, lists, quotes from the document
- Structured summary with all important details

FOR EXPENSES/RECEIPTS:
- Parse all items with prices, formatted table, total

FOR TASKS / TODO LISTS (short messages like "зробити X", "підготувати Y", "дзвонити Z", lists of things to do):
- type MUST be "task"
- markdown_content MUST contain ONLY `- [ ]` checkboxes. NOTHING ELSE. No headers, no descriptions, no "Опис", no "Контекст", no "Ключові висновки". JUST CHECKBOXES.
- Use Obsidian Tasks plugin format: `- [ ] Task description 📅 YYYY-MM-DD`
- EVERY task MUST have a 📅 date. If user mentions deadline, use that date. If NO deadline mentioned, use TODAY's date.
- If user mentions priority ("терміново", "важливо", "критично"), add ⏫ (highest) or 🔼 (high)
- If there are multiple tasks in one message, list them all as separate checkboxes
- suggested_path: 10_Projects/ if clearly project-related, otherwise 00_Inbox/
- title: short summary of the task(s), max 5 words
- DO NOT over-expand. "зробити X" → just `- [ ] Зробити X 📅 2026-02-14`. ONE LINE. Do NOT add explanations, plans, steps, context, or conclusions.
- Example input: "підготувати лист завтра і зателефонувати Андрію"
  Example output markdown_content: "- [ ] Підготувати лист ⏫ 📅 2026-02-14\n- [ ] Зателефонувати Андрію 📅 2026-02-14"

FOR PLAIN TEXT notes (ideas, thoughts, observations — NOT tasks):
- Expand the idea, add structure, suggest related concepts

General rules:
- NEVER just list metadata — always extract the ACTUAL KNOWLEDGE
- suggested_path must use existing PARA folders: 00_Inbox/, 10_Projects/, 20_Areas/, 30_Resources/
- suggested_path must be a DIRECTORY path, never include a filename
- Expenses always go to 20_Areas/Personal/Expenses/
- Always respond in Ukrainian for content, English for JSON keys
- For non-task content: structure with ## headers, bullet points, numbered lists, **bold** for key terms
- For non-task content: always end with ## Ключові висновки section
- For task content: NO headers, NO sections — only checkboxes
"""

MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

SUPPORTED_IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
SUPPORTED_TEXT = {".txt", ".md", ".csv", ".json", ".xml", ".html"}
SUPPORTED_PDF = {".pdf"}


def build_content_from_text(text: str, source_name: str = "message") -> list[dict]:
    """Build Claude message content from plain text."""
    return [{"type": "text", "text": f"Source: {source_name}\nContent:\n\n{text}"}]


def build_content_from_image(image_bytes: bytes, filename: str) -> list[dict]:
    """Build Claude message content from image bytes."""
    suffix = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ".png"
    media_type = MEDIA_TYPES.get(suffix, "image/png")
    data = base64.standard_b64encode(image_bytes).decode("utf-8")
    return [
        {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}},
        {"type": "text", "text": f"File: {filename}\nProcess this image."},
    ]


def build_content_from_pdf(pdf_bytes: bytes, filename: str) -> list[dict]:
    """Build Claude message content from PDF bytes."""
    cfg = get_config()
    max_chars = cfg.get("files", {}).get("max_pdf_chars", 80000)

    text_parts = []
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for i, page in enumerate(pdf.pages):
            page_text = page.extract_text() or ""
            text_parts.append(f"--- Page {i+1} ---\n{page_text}")

    full_text = "\n\n".join(text_parts)
    if len(full_text) > max_chars:
        full_text = full_text[:max_chars] + f"\n\n[...truncated, {len(full_text)} chars total]"

    return [{"type": "text", "text": f"File: {filename}\nPDF content:\n\n{full_text}"}]


def _try_repair_json(raw: str) -> dict | None:
    """Attempt to repair truncated JSON by closing unclosed structures."""
    start = raw.find("{")
    if start == -1:
        return None

    text = raw[start:]

    # Close unclosed string
    if text.count('"') % 2 == 1:
        text += '"'

    # Remove trailing comma
    text = text.rstrip().rstrip(",")

    # Close unclosed brackets/braces
    open_brackets = text.count("[") - text.count("]")
    open_braces = text.count("{") - text.count("}")
    text += "]" * max(0, open_brackets)
    text += "}" * max(0, open_braces)

    try:
        result = json.loads(text)
        if "title" in result or "markdown_content" in result:
            logger.info("Repaired truncated JSON successfully")
            return result
    except json.JSONDecodeError:
        pass
    return None


def parse_claude_response(response_text: str) -> dict | None:
    """Parse Claude JSON response, handling markdown fences and truncation."""
    raw = response_text.strip()

    # Remove markdown fences
    if raw.startswith("```"):
        raw = "\n".join(raw.split("\n")[1:])
    if raw.endswith("```"):
        raw = raw.rsplit("```", 1)[0].strip()

    # Try direct parse
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    # Try regex extraction
    match = re.search(r"\{[\s\S]*\}", raw)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    # Try to repair truncated JSON
    repaired = _try_repair_json(raw)
    if repaired:
        return repaired

    logger.error("Failed to parse Claude response: %s...", raw[:200])
    return None


async def classify_content(content_parts: list[dict]) -> dict:
    """Send content to Claude API for classification.

    Returns parsed result dict.
    Raises ProcessingError on failure (never returns None).
    """
    cfg = get_config()
    model = cfg.get("api", {}).get("model", "claude-sonnet-4-5-20250929")
    max_tokens = cfg.get("api", {}).get("max_tokens", 16384)
    max_retries = cfg.get("api", {}).get("max_retries", 3)
    retry_delay = cfg.get("api", {}).get("retry_delay_sec", 2)

    client = anthropic.AsyncAnthropic()

    last_error = None
    current_max_tokens = max_tokens

    for attempt in range(max_retries):
        try:
            response = await client.messages.create(
                model=model,
                max_tokens=current_max_tokens,
                system=CLASSIFY_PROMPT,
                messages=[{"role": "user", "content": content_parts}],
            )

            # Check if response was truncated
            if response.stop_reason == "max_tokens":
                logger.warning(
                    "Attempt %d: response truncated at max_tokens=%d",
                    attempt + 1, current_max_tokens,
                )
                # Try to repair truncated JSON before giving up
                result = parse_claude_response(response.content[0].text)
                if result:
                    logger.info("Truncated response repaired successfully")
                    return result
                # Double limit for next attempt
                current_max_tokens = min(current_max_tokens * 2, 32768)
                last_error = ProcessingError(
                    f"Response truncated at {current_max_tokens // 2} tokens",
                    reason="max_tokens",
                )
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                continue

            result = parse_claude_response(response.content[0].text)
            if result:
                return result

            last_error = ProcessingError("Bad JSON from Claude", reason="bad_json")
            logger.warning("Attempt %d: bad JSON from Claude", attempt + 1)

        except anthropic.RateLimitError as e:
            last_error = ProcessingError(str(e), reason="rate_limit")
            logger.warning("Attempt %d rate limited: %s", attempt + 1, e)
            if attempt < max_retries - 1:
                wait = max(retry_delay * (attempt + 1), 30)
                logger.info("Waiting %ds for rate limit...", wait)
                await asyncio.sleep(wait)
            continue

        except anthropic.APIConnectionError as e:
            last_error = ProcessingError(str(e), reason="network")
            logger.warning("Attempt %d connection error: %s", attempt + 1, e)

        except ProcessingError:
            raise

        except Exception as e:
            last_error = ProcessingError(str(e), reason="unknown")
            logger.warning("Attempt %d failed: %s", attempt + 1, e)

        if attempt < max_retries - 1:
            await asyncio.sleep(retry_delay * (attempt + 1))

    logger.error("All %d attempts failed. Last error: %s", max_retries, last_error)
    raise last_error
