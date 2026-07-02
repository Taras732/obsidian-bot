"""Persistent retry queue for failed Telegram messages.

Stores failed messages in a JSON file and manages auto-retry
with exponential backoff.
"""

import json
import os
import uuid
import asyncio
import random
import logging
from pathlib import Path
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)


def _default_queue_file() -> Path:
    env = os.environ.get("FAILED_QUEUE_FILE")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "failed_queue.json"


QUEUE_FILE = _default_queue_file()
MAX_AUTO_RETRIES = 3
BASE_RETRY_DELAY = 30  # seconds


class FailedMessageQueue:
    """Persistent queue for failed message processing."""

    def __init__(self, file_path: Path | None = None):
        self._file = file_path if file_path is not None else _default_queue_file()
        self._file.parent.mkdir(parents=True, exist_ok=True)
        self._items: list[dict] = []
        self._lock = asyncio.Lock()
        self._load()

    def _load(self):
        if self._file.exists():
            try:
                self._items = json.loads(self._file.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                logger.warning("Failed to load queue file, starting fresh")
                self._items = []
        else:
            self._items = []

    def _save(self):
        self._file.write_text(
            json.dumps(self._items, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )

    async def add(
        self,
        chat_id: int,
        message_id: int,
        status_message_id: int | None,
        content_type: str,
        content_data: dict,
        error_reason: str,
        error_message: str,
    ) -> dict:
        """Add a failed message to the queue. Returns the queue item."""
        async with self._lock:
            item = {
                "id": str(uuid.uuid4())[:8],
                "chat_id": chat_id,
                "message_id": message_id,
                "status_message_id": status_message_id,
                "content_type": content_type,
                "content_data": content_data,
                "error_reason": error_reason,
                "error_message": error_message,
                "retry_count": 0,
                "max_retries": MAX_AUTO_RETRIES,
                "created_at": datetime.now().isoformat(),
                "next_retry_at": self._calc_next_retry(0, error_reason),
                "status": "pending",
            }
            self._items.append(item)
            self._save()
            logger.info("Queued failed message %s (%s: %s)", item["id"], error_reason, error_message[:80])
            return item

    async def get_pending(self) -> list[dict]:
        """Get items ready for auto-retry (next_retry_at <= now)."""
        async with self._lock:
            now = datetime.now()
            return [
                item for item in self._items
                if item["status"] == "pending"
                and item.get("next_retry_at")
                and datetime.fromisoformat(item["next_retry_at"]) <= now
            ]

    async def get_all_active(self) -> list[dict]:
        """Get all non-completed items."""
        async with self._lock:
            return [i for i in self._items if i["status"] in ("pending", "retrying")]

    async def mark_retrying(self, item_id: str):
        async with self._lock:
            item = self._find(item_id)
            if item:
                item["status"] = "retrying"
                self._save()

    async def mark_completed(self, item_id: str):
        async with self._lock:
            item = self._find(item_id)
            if item:
                item["status"] = "completed"
                self._save()
                logger.info("Queue item %s completed", item_id)

    async def mark_failed(self, item_id: str, error_reason: str, error_message: str):
        """Mark retry as failed, schedule next attempt or stop auto-retry."""
        async with self._lock:
            item = self._find(item_id)
            if not item:
                return
            item["retry_count"] += 1
            item["error_reason"] = error_reason
            item["error_message"] = error_message
            if item["retry_count"] >= item["max_retries"]:
                item["status"] = "pending"
                item["next_retry_at"] = None  # no more auto-retry
                logger.info("Queue item %s exhausted auto-retries", item_id)
            else:
                item["status"] = "pending"
                item["next_retry_at"] = self._calc_next_retry(
                    item["retry_count"], error_reason
                )
                logger.info("Queue item %s scheduled retry at %s", item_id, item["next_retry_at"])
            self._save()

    async def remove(self, item_id: str):
        async with self._lock:
            self._items = [i for i in self._items if i["id"] != item_id]
            self._save()

    async def cleanup_old(self, days: int = 7):
        """Remove completed items older than N days."""
        async with self._lock:
            cutoff = datetime.now() - timedelta(days=days)
            before = len(self._items)
            self._items = [
                i for i in self._items
                if i["status"] in ("pending", "retrying")
                or datetime.fromisoformat(i["created_at"]) > cutoff
            ]
            removed = before - len(self._items)
            if removed:
                self._save()
                logger.info("Cleaned up %d old queue items", removed)

    def _find(self, item_id: str) -> dict | None:
        for item in self._items:
            if item["id"] == item_id:
                return item
        return None

    @staticmethod
    def _calc_next_retry(retry_count: int, error_reason: str) -> str:
        """Calculate next retry time with exponential backoff + jitter."""
        if error_reason == "rate_limit":
            delay = 60 * (2 ** retry_count)  # 60s, 120s, 240s
        else:
            delay = BASE_RETRY_DELAY * (2 ** retry_count)  # 30s, 60s, 120s
        delay += random.randint(0, 10)
        return (datetime.now() + timedelta(seconds=delay)).isoformat()
