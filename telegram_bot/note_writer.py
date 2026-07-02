"""Save processed content as Obsidian .md notes.

Extracted from inbox_processor.py — adapted for both file-based
processor and Telegram bot (no file move, different frontmatter).
"""

import logging
from pathlib import Path
from datetime import datetime

from .config import get_vault_path, get_expenses_dir

logger = logging.getLogger(__name__)


def save_note(
    result: dict,
    source_name: str,
    source_type: str = "telegram",
    original_filename: str | None = None,
) -> Path | None:
    """Save classified content as .md note in the appropriate PARA folder.

    Args:
        result: Parsed Claude response with type, title, suggested_path, etc.
        source_name: Human-readable source description.
        source_type: "telegram" | "file" | "text".
        original_filename: Original filename if applicable.

    Returns:
        Path to created file, or None on error.
    """
    vault_root = get_vault_path()
    suggested_path = result.get("suggested_path", "00_Inbox/")
    title = result.get("title", source_name)
    tags = result.get("tags", [])
    markdown = result.get("markdown_content", result.get("summary", ""))

    # Strip filename from suggested_path if API returned it
    sp = Path(suggested_path)
    if sp.suffix:
        suggested_path = str(sp.parent)

    # Ensure target directory exists
    target_dir = vault_root / suggested_path
    target_dir.mkdir(parents=True, exist_ok=True)

    # Build safe filename
    safe_title = "".join(c for c in title if c not in r'\/:*?"<>|').strip()
    if not safe_title:
        safe_title = source_name or "note"
    target_file = target_dir / f"{safe_title}.md"

    # Don't overwrite existing files
    if target_file.exists():
        target_file = target_dir / f"{safe_title}_{datetime.now():%Y%m%d_%H%M%S}.md"

    # Build frontmatter
    fm_lines = [
        "---",
        f'source: "{source_type}"',
    ]
    if source_type == "telegram":
        fm_lines.append(f'telegram_from: "{source_name}"')
    if original_filename:
        fm_lines.append(f'original_filename: "{original_filename}"')
    fm_lines.append(f"processed: {datetime.now():%Y-%m-%d %H:%M}")
    fm_lines.append(f"type: {result.get('type', 'note')}")
    fm_lines.append("status: unread")
    if tags:
        fm_lines.append(f"tags: [{', '.join(tags)}]")
    fm_lines.append("---\n")

    # For tasks: skip the title header, just show checkboxes directly
    note_type = result.get("type", "note")
    if note_type == "task":
        content = "\n".join(fm_lines) + f"\n# {title}\n\n{markdown}\n"
    elif markdown.lstrip().startswith("#"):
        # markdown_content already has a header — don't duplicate
        content = "\n".join(fm_lines) + f"\n{markdown}\n"
    else:
        content = "\n".join(fm_lines) + f"\n# {title}\n\n{markdown}\n"
    target_file.write_text(content, encoding="utf-8")

    rel_path = target_file.relative_to(vault_root)
    logger.info("Saved: %s", rel_path)
    return target_file


def append_expenses(expense_data: dict) -> Path | None:
    """Append expense items to the current month's expense file.

    Returns:
        Path to the expense file, or None if no items.
    """
    expenses_dir = get_expenses_dir()
    expenses_dir.mkdir(parents=True, exist_ok=True)

    month_file = expenses_dir / f"{datetime.now():%Y-%m}.md"

    items = expense_data.get("items", [])
    if not items:
        return None

    date = expense_data.get("date", datetime.now().strftime("%Y-%m-%d"))

    # Create file with header if new
    if not month_file.exists():
        header = f"# Витрати — {datetime.now():%Y-%m}\n\n"
        header += "| Дата | Опис | Категорія | Сума | Валюта |\n"
        header += "| :--- | :--- | :--- | ---: | :--- |\n"
        month_file.write_text(header, encoding="utf-8")

    # Append rows
    rows = ""
    for item in items:
        desc = item.get("description", "—")
        amount = item.get("amount", 0)
        currency = item.get("currency", "UAH")
        category = item.get("category", "other")
        rows += f"| {date} | {desc} | {category} | {amount} | {currency} |\n"

    with open(month_file, "a", encoding="utf-8") as f:
        f.write(rows)

    total = sum(item.get("amount", 0) for item in items)
    logger.info("Expenses: +%d items (%.2f %s) -> %s", len(items), total,
                items[0].get("currency", "UAH"), month_file.name)
    return month_file
