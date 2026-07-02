"""Obsidian Inbox Telegram Bot.

Receives text, photos, and documents in Telegram,
processes them via Claude API, saves structured .md notes
to the Obsidian vault, and syncs via git.

Usage:
    export TELEGRAM_BOT_TOKEN=...
    export TELEGRAM_OWNER_ID=...
    export ANTHROPIC_API_KEY=...
    python -m telegram_bot.bot
"""

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

from aiogram import Bot, Dispatcher, Router, F, BaseMiddleware
from aiogram.types import (
    Message, TelegramObject, CallbackQuery, BotCommand,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiogram.filters import Command
from aiogram.client.default import DefaultBotProperties

from .config import get_bot_token, get_owner_id, get_vault_path
from .processing import (
    ProcessingError,
    build_content_from_text,
    build_content_from_image,
    build_content_from_pdf,
    classify_content,
    SUPPORTED_IMAGES,
    SUPPORTED_TEXT,
    SUPPORTED_PDF,
)
from .note_writer import save_note, append_expenses
from .git_sync import commit_and_push
from .url_processor import detect_urls, extract_url_content, classify_url
from .failed_queue import FailedMessageQueue

# --- Logging ---
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

# Load .env if python-dotenv available
try:
    from dotenv import load_dotenv
    env_path = Path(__file__).resolve().parent / ".env"
    if not env_path.exists():
        env_path = get_vault_path() / ".env"
    if env_path.exists():
        load_dotenv(env_path)
except ImportError:
    pass

# --- Bot setup ---
router = Router()
dp = Dispatcher()

OWNER_ID = get_owner_id()
failed_queue = FailedMessageQueue()


# --- Security: owner-only middleware ---
class OwnerOnlyMiddleware(BaseMiddleware):
    """Only allow messages and callbacks from the bot owner."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = None
        if isinstance(event, Message):
            user = event.from_user
        elif isinstance(event, CallbackQuery):
            user = event.from_user
        if user and user.id != OWNER_ID:
            logger.warning("Unauthorized: user %d", user.id)
            return
        return await handler(event, data)


router.message.middleware(OwnerOnlyMiddleware())
router.callback_query.middleware(OwnerOnlyMiddleware())
dp.include_router(router)


# ============================================================
# Keyboard helpers
# ============================================================

def _retry_keyboard(queue_item_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Повторити", callback_data=f"retry:{queue_item_id}"),
        InlineKeyboardButton(text="Видалити", callback_data=f"drop:{queue_item_id}"),
    ]])


def _success_keyboard(note_rel_path: str) -> InlineKeyboardMarkup | None:
    cb = f"read:{note_rel_path}"
    if len(cb.encode("utf-8")) > 64:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Прочитано", callback_data=cb),
    ]])


_REASON_LABELS = {
    "bad_json": "Некоректна відповідь (JSON)",
    "rate_limit": "Перевищено ліміт запитів",
    "max_tokens": "Відповідь занадто довга",
    "network": "Помилка мережі",
    "unknown": "Невідома помилка",
}


# ============================================================
# Commands
# ============================================================

@router.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer(
        "Obsidian Inbox Bot\n\n"
        "Надсилай мені:\n"
        "- Текст — створю нотатку\n"
        "- Фото — розпізнаю і класифікую\n"
        "- Документ (PDF, зображення, текст) — обробляю і збережу\n"
        "- Посилання (YouTube, TikTok, веб) — витягну знання\n\n"
        "Команди:\n"
        "/start — цей текст\n"
        "/status — стан синхронізації\n"
        "/retry — повторити невдалі\n"
        "/queue — черга обробки"
    )


@router.message(Command("status"))
async def cmd_status(message: Message):
    vault = get_vault_path()
    try:
        import subprocess
        result = subprocess.run(
            ["git", "log", "--oneline", "-5"],
            cwd=str(vault), capture_output=True, text=True,
        )
        last_commits = result.stdout.strip() or "no commits"
    except Exception:
        last_commits = "git unavailable"

    active = await failed_queue.get_all_active()
    queue_info = f"В черзі: {len(active)}" if active else "Черга порожня"

    await message.answer(
        f"Vault: {vault}\n{queue_info}\n\n"
        f"Останні коміти:\n```\n{last_commits}\n```",
        parse_mode="Markdown",
    )


@router.message(Command("retry"))
async def cmd_retry(message: Message, bot: Bot):
    """Show failed messages with retry buttons."""
    items = await failed_queue.get_all_active()
    if not items:
        await message.answer("Черга порожня. Всі повідомлення оброблено.")
        return

    for item in items[-10:]:
        ct = item["content_type"]
        reason = _REASON_LABELS.get(item["error_reason"], item["error_reason"])
        created = item["created_at"][:16].replace("T", " ")
        retries = item["retry_count"]

        if ct == "text":
            preview = item["content_data"].get("text", "")[:80]
        elif ct == "url":
            preview = item["content_data"].get("url", "")
        elif ct == "photo":
            preview = "Фото"
        else:
            preview = item["content_data"].get("file_name", "Документ")

        text = (
            f"{preview}\n"
            f"Помилка: {reason}\n"
            f"Спроб: {retries}/{item['max_retries']}  |  {created}"
        )
        await message.answer(text, reply_markup=_retry_keyboard(item["id"]))


@router.message(Command("queue"))
async def cmd_queue(message: Message):
    """Show queue status summary."""
    items = await failed_queue.get_all_active()
    if not items:
        await message.answer("Черга порожня.")
        return

    by_reason: dict[str, int] = {}
    for item in items:
        r = item["error_reason"]
        by_reason[r] = by_reason.get(r, 0) + 1

    lines = [f"Повідомлень в черзі: {len(items)}\n"]
    for reason, count in by_reason.items():
        lines.append(f"  {_REASON_LABELS.get(reason, reason)}: {count}")

    next_retries = [i["next_retry_at"] for i in items if i.get("next_retry_at")]
    if next_retries:
        nearest = min(next_retries)[:16].replace("T", " ")
        lines.append(f"\nНаступна авто-спроба: {nearest}")
    else:
        lines.append("\nАвто-спроби вичерпано. /retry для ручної.")

    await message.answer("\n".join(lines))


# ============================================================
# Callback handlers
# ============================================================

@router.callback_query(F.data.startswith("retry:"))
async def cb_retry(callback: CallbackQuery, bot: Bot):
    item_id = callback.data.split(":", 1)[1]
    items = await failed_queue.get_all_active()
    item = next((i for i in items if i["id"] == item_id), None)
    if not item:
        await callback.answer("Вже оброблено або видалено.")
        return
    await callback.answer("Повторюю...")
    await callback.message.edit_text("Повторна обробка...")
    await _process_queue_item(item, bot, callback.message)


@router.callback_query(F.data.startswith("drop:"))
async def cb_dismiss(callback: CallbackQuery):
    item_id = callback.data.split(":", 1)[1]
    await failed_queue.remove(item_id)
    await callback.answer("Видалено з черги.")
    try:
        await callback.message.edit_text(
            (callback.message.text or "") + "\n\n[Видалено з черги]",
            reply_markup=None,
        )
    except Exception:
        pass


@router.callback_query(F.data.startswith("read:"))
async def cb_mark_read(callback: CallbackQuery):
    rel_path = callback.data.split(":", 1)[1]
    vault_root = get_vault_path()
    note_file = vault_root / rel_path

    if not note_file.exists():
        await callback.answer("Файл не знайдено.")
        return
    try:
        content = note_file.read_text(encoding="utf-8")
        updated = content.replace("status: unread", "status: read", 1)
        if updated != content:
            note_file.write_text(updated, encoding="utf-8")
            await commit_and_push([note_file], f"mark read: {Path(rel_path).stem}")
            await callback.answer("Прочитано!")
        else:
            await callback.answer("Вже прочитано.")
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception as e:
        await callback.answer(f"Помилка: {e}")


# ============================================================
# Message handlers
# ============================================================

@router.message(F.photo)
async def handle_photo(message: Message, bot: Bot):
    status_msg = await message.reply("Обробляю фото...")
    try:
        photo = message.photo[-1]
        file = await bot.get_file(photo.file_id)
        bio = await bot.download_file(file.file_path)
        image_bytes = bio.read()
        filename = f"photo_{photo.file_id[:8]}.jpg"

        content = build_content_from_image(image_bytes, filename)
        if message.caption:
            content.append({"type": "text", "text": f"User note: {message.caption}"})

        result = await classify_content(content)
        note_path = save_note(result, "photo", source_type="telegram", original_filename=filename)
        await _save_and_reply(status_msg, result, note_path)

    except ProcessingError as e:
        await _handle_processing_error(e, message, status_msg, "photo", {
            "file_id": message.photo[-1].file_id,
            "caption": message.caption or "",
        })
    except Exception as e:
        await _handle_generic_error(e, message, status_msg, "photo", {
            "file_id": message.photo[-1].file_id,
            "caption": message.caption or "",
        })


@router.message(F.document)
async def handle_document(message: Message, bot: Bot):
    doc = message.document
    filename = doc.file_name or "document"
    suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""

    if suffix not in (SUPPORTED_IMAGES | SUPPORTED_TEXT | SUPPORTED_PDF):
        await message.reply(f"Непідтримуваний формат: {suffix}\n"
                            f"Підтримуються: PDF, зображення, текст")
        return

    status_msg = await message.reply(f"Обробляю {filename}...")
    try:
        file = await bot.get_file(doc.file_id)
        bio = await bot.download_file(file.file_path)
        file_bytes = bio.read()

        if suffix in SUPPORTED_PDF:
            content = build_content_from_pdf(file_bytes, filename)
        elif suffix in SUPPORTED_IMAGES:
            content = build_content_from_image(file_bytes, filename)
        else:
            text = file_bytes.decode("utf-8", errors="replace")
            content = build_content_from_text(text, filename)

        if message.caption:
            content.append({"type": "text", "text": f"User note: {message.caption}"})

        result = await classify_content(content)
        note_path = save_note(result, "document", source_type="telegram", original_filename=filename)
        await _save_and_reply(status_msg, result, note_path)

    except ProcessingError as e:
        await _handle_processing_error(e, message, status_msg, "document", {
            "file_id": doc.file_id,
            "file_name": filename,
            "caption": message.caption or "",
        })
    except Exception as e:
        await _handle_generic_error(e, message, status_msg, "document", {
            "file_id": doc.file_id,
            "file_name": filename,
            "caption": message.caption or "",
        })


@router.message(F.text & ~F.text.startswith("/"))
async def handle_text(message: Message):
    text = message.text.strip()
    if not text:
        return

    urls = detect_urls(text)
    if urls:
        await _handle_urls(message, urls, text)
        return

    status_msg = await message.reply("Обробляю текст...")
    try:
        content = build_content_from_text(text, "telegram_message")
        result = await classify_content(content)
        note_path = save_note(result, "text", source_type="telegram")
        await _save_and_reply(status_msg, result, note_path)

    except ProcessingError as e:
        await _handle_processing_error(e, message, status_msg, "text", {
            "text": text,
            "source_name": "telegram_message",
        })
    except Exception as e:
        await _handle_generic_error(e, message, status_msg, "text", {
            "text": text,
            "source_name": "telegram_message",
        })


async def _handle_urls(message: Message, urls: list[str], original_text: str):
    for url in urls:
        url_type = classify_url(url)
        type_labels = {"youtube": "YouTube", "tiktok": "TikTok", "web": "веб-сторінку"}
        label = type_labels.get(url_type, "посилання")
        status_msg = await message.reply(f"Завантажую {label}...")

        url_data = None
        try:
            url_data = await extract_url_content(url)
            if not url_data:
                await status_msg.edit_text(f"Не вдалось завантажити: {url}")
                continue

            extracted_text = url_data["text"]

            user_comment = original_text
            for u in urls:
                user_comment = user_comment.replace(u, "").strip()
            if user_comment:
                extracted_text += f"\n\nUser note: {user_comment}"

            content = build_content_from_text(extracted_text, f"{url_type}: {url}")
            await status_msg.edit_text(f"Аналізую {label}...")

            result = await classify_content(content)
            note_path = save_note(result, url_type, source_type="telegram", original_filename=url)
            await _save_and_reply(status_msg, result, note_path)

        except ProcessingError as e:
            await _handle_processing_error(e, message, status_msg, "url", {
                "url": url,
                "url_type": url_type,
                "original_text": original_text,
                "extracted_text": url_data["text"] if url_data else "",
            })
        except Exception as e:
            await _handle_generic_error(e, message, status_msg, "url", {
                "url": url,
                "url_type": url_type,
                "original_text": original_text,
            })


# ============================================================
# Shared helpers
# ============================================================

async def _save_and_reply(status_msg: Message, result: dict, note_path: Path | None):
    """Handle expenses, git sync, and reply with result."""
    files_to_sync = [note_path] if note_path else []
    if result.get("expense_data"):
        exp_path = append_expenses(result["expense_data"])
        if exp_path:
            files_to_sync.append(exp_path)

    sync_ok = await commit_and_push(files_to_sync, result.get("title", "note"))
    await _reply_result(status_msg, result, note_path, sync_ok)


async def _reply_result(status_msg: Message, result: dict, note_path: Path | None, sync_ok: bool):
    vault_root = get_vault_path()
    title = result.get("title", "---")
    rtype = result.get("type", "---")
    tags = result.get("tags", [])
    summary = result.get("summary", "")

    rel_path = note_path.relative_to(vault_root) if note_path else "---"
    sync_status = "OK" if sync_ok else "failed"

    lines = [f"*{title}*", f"Type: {rtype}", f"Path: {rel_path}"]
    if tags:
        lines.append(f"Tags: {', '.join(f'#{t}' for t in tags)}")
    if summary:
        lines.append(f"\n{summary}")
    if result.get("expense_data"):
        items = result["expense_data"].get("items", [])
        total = sum(i.get("amount", 0) for i in items)
        currency = items[0].get("currency", "UAH") if items else "UAH"
        lines.append(f"\nExpenses: {len(items)} items, {total} {currency}")
    lines.append(f"\nGit sync: {sync_status}")

    keyboard = None
    if note_path:
        rel_str = str(rel_path).replace("\\", "/")
        keyboard = _success_keyboard(rel_str)

    await status_msg.edit_text("\n".join(lines), reply_markup=keyboard)


async def _handle_processing_error(
    error: ProcessingError, message: Message, status_msg: Message,
    content_type: str, content_data: dict,
):
    logger.error("Processing failed (%s): %s", error.reason, error)
    item = await failed_queue.add(
        chat_id=message.chat.id,
        message_id=message.message_id,
        status_message_id=status_msg.message_id,
        content_type=content_type,
        content_data=content_data,
        error_reason=error.reason,
        error_message=str(error),
    )
    reason_label = _REASON_LABELS.get(error.reason, str(error))
    await status_msg.edit_text(
        f"Помилка: {reason_label}\nЗбережено в чергу для повторної обробки.",
        reply_markup=_retry_keyboard(item["id"]),
    )


async def _handle_generic_error(
    error: Exception, message: Message, status_msg: Message,
    content_type: str, content_data: dict,
):
    logger.exception("Unexpected error processing %s", content_type)
    item = await failed_queue.add(
        chat_id=message.chat.id,
        message_id=message.message_id,
        status_message_id=status_msg.message_id,
        content_type=content_type,
        content_data=content_data,
        error_reason="unknown",
        error_message=str(error),
    )
    await status_msg.edit_text(
        f"Помилка: {error}\nЗбережено в чергу.",
        reply_markup=_retry_keyboard(item["id"]),
    )


# ============================================================
# Queue item re-processing
# ============================================================

async def _process_queue_item(item: dict, bot: Bot, status_msg: Message | None = None):
    """Re-process a failed queue item."""
    await failed_queue.mark_retrying(item["id"])
    content_type = item["content_type"]
    content_data = item["content_data"]
    chat_id = item["chat_id"]

    try:
        if content_type == "text":
            content_parts = build_content_from_text(
                content_data["text"],
                content_data.get("source_name", "telegram_message"),
            )
        elif content_type == "photo":
            file = await bot.get_file(content_data["file_id"])
            bio = await bot.download_file(file.file_path)
            image_bytes = bio.read()
            filename = f"photo_{content_data['file_id'][:8]}.jpg"
            content_parts = build_content_from_image(image_bytes, filename)
            if content_data.get("caption"):
                content_parts.append({"type": "text", "text": f"User note: {content_data['caption']}"})

        elif content_type == "document":
            file = await bot.get_file(content_data["file_id"])
            bio = await bot.download_file(file.file_path)
            file_bytes = bio.read()
            filename = content_data["file_name"]
            suffix = ("." + filename.rsplit(".", 1)[-1].lower()) if "." in filename else ""
            if suffix in SUPPORTED_PDF:
                content_parts = build_content_from_pdf(file_bytes, filename)
            elif suffix in SUPPORTED_IMAGES:
                content_parts = build_content_from_image(file_bytes, filename)
            else:
                text = file_bytes.decode("utf-8", errors="replace")
                content_parts = build_content_from_text(text, filename)
            if content_data.get("caption"):
                content_parts.append({"type": "text", "text": f"User note: {content_data['caption']}"})

        elif content_type == "url":
            extracted_text = content_data.get("extracted_text", "")
            if not extracted_text:
                url_data = await extract_url_content(content_data["url"])
                if not url_data:
                    raise ProcessingError("URL extraction failed", reason="network")
                extracted_text = url_data["text"]
            source_label = f"{content_data.get('url_type', 'web')}: {content_data['url']}"
            content_parts = build_content_from_text(extracted_text, source_label)
        else:
            raise ProcessingError(f"Unknown content type: {content_type}", reason="unknown")

        result = await classify_content(content_parts)

        source_name = {"text": "text", "photo": "photo", "document": "document"}.get(
            content_type, content_data.get("url_type", "web")
        )
        original_filename = content_data.get("file_name") or content_data.get("url")
        note_path = save_note(result, source_name, source_type="telegram", original_filename=original_filename)

        files_to_sync = [note_path] if note_path else []
        if result.get("expense_data"):
            exp_path = append_expenses(result["expense_data"])
            if exp_path:
                files_to_sync.append(exp_path)

        sync_ok = await commit_and_push(files_to_sync, result.get("title", source_name))
        await failed_queue.mark_completed(item["id"])

        if status_msg:
            await _reply_result(status_msg, result, note_path, sync_ok)
        else:
            msg = await bot.send_message(chat_id, "Повторна обробка завершена!")
            await _reply_result(msg, result, note_path, sync_ok)

    except ProcessingError as e:
        logger.error("Retry failed for %s: %s", item["id"], e)
        await failed_queue.mark_failed(item["id"], e.reason, str(e))
        if status_msg:
            remaining = item["max_retries"] - item["retry_count"] - 1
            text = f"Повторна обробка не вдалась: {_REASON_LABELS.get(e.reason, str(e))}"
            if remaining > 0:
                text += f"\nЗалишилось авто-спроб: {remaining}"
            else:
                text += "\nАвто-спроби вичерпано. Натисни 'Повторити'."
            await status_msg.edit_text(text, reply_markup=_retry_keyboard(item["id"]))

    except Exception as e:
        logger.exception("Unexpected error during retry of %s", item["id"])
        await failed_queue.mark_failed(item["id"], "unknown", str(e))
        if status_msg:
            await status_msg.edit_text(
                f"Помилка: {e}",
                reply_markup=_retry_keyboard(item["id"]),
            )


# ============================================================
# Background auto-retry loop
# ============================================================

async def _auto_retry_loop(bot: Bot):
    await asyncio.sleep(10)
    logger.info("Auto-retry loop started")

    while True:
        try:
            await failed_queue.cleanup_old(days=7)
            pending = await failed_queue.get_pending()
            for item in pending:
                logger.info("Auto-retrying %s (attempt %d/%d)",
                            item["id"], item["retry_count"] + 1, item["max_retries"])
                await _process_queue_item(item, bot, status_msg=None)
                await asyncio.sleep(5)
        except Exception as e:
            logger.exception("Error in auto-retry loop: %s", e)

        await asyncio.sleep(30)


# ============================================================
# Main
# ============================================================

async def main():
    token = get_bot_token()
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=None))

    await bot.set_my_commands([
        BotCommand(command="start", description="Стартове повідомлення"),
        BotCommand(command="status", description="Стан синхронізації"),
        BotCommand(command="retry", description="Повторити невдалі"),
        BotCommand(command="queue", description="Черга обробки"),
    ])

    logger.info("Bot starting... Owner ID: %d", OWNER_ID)
    logger.info("Vault path: %s", get_vault_path())

    asyncio.create_task(_auto_retry_loop(bot))

    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
