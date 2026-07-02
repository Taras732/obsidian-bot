"""Git sync module — commit and push changes to GitHub."""

import asyncio
import logging
from pathlib import Path

from .config import get_vault_path

logger = logging.getLogger(__name__)


class GitSyncError(Exception):
    pass


async def _run_git(args: list[str], cwd: Path) -> str:
    """Run a git command asynchronously."""
    cmd = ["git"] + args
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()

    if proc.returncode != 0:
        err_msg = stderr.decode("utf-8", errors="replace").strip()
        logger.error("git %s failed: %s", args[0], err_msg)
        raise GitSyncError(f"git {args[0]} failed: {err_msg}")

    return stdout.decode("utf-8", errors="replace").strip()


async def commit_and_push(file_paths: list[Path], message: str) -> bool:
    """Stage files and commit locally with a descriptive message.

    NOTE: pull/push are intentionally NOT done here. This container has no ssh
    client/key, and the host cron `vault-sync.sh` already fetches, merges and
    pushes /home/taras/vault to origin/main every 5 minutes — it is the single
    source of remote sync. Attempting to push from here only produced noisy
    "cannot run ssh" errors and risked two competing pushers. We keep the local
    commit so git history still carries the descriptive "telegram-bot: <title>"
    message; the host cron picks it up and pushes it.

    Args:
        file_paths: List of absolute file paths to stage.
        message: Commit message.

    Returns:
        True on success (committed or nothing to commit), False on failure.
    """
    vault_root = get_vault_path()

    try:
        # Stage specific files
        for fp in file_paths:
            rel = fp.relative_to(vault_root)
            await _run_git(["add", str(rel)], vault_root)

        # Check if there's anything to commit
        status = await _run_git(["status", "--porcelain"], vault_root)
        if not status.strip():
            logger.info("Nothing to commit")
            return True

        # Commit locally — the host cron (vault-sync.sh) pushes to origin.
        await _run_git(["commit", "-m", f"telegram-bot: {message}"], vault_root)

        logger.info("Committed locally (host cron will push): %s", message)
        return True

    except GitSyncError as e:
        logger.error("Local commit failed: %s", e)
        return False
