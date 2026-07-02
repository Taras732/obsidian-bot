"""Configuration loader for Obsidian Telegram Bot.

Reads environment variables and config.yaml.
"""

import os
from pathlib import Path

import yaml

_config: dict | None = None


def get_config() -> dict:
    """Load and cache config from config.yaml."""
    global _config
    if _config is not None:
        return _config

    # config.yaml lives next to the telegram_bot/ package
    config_dir = Path(__file__).resolve().parent.parent
    config_path = config_dir / "config.yaml"
    local_path = config_dir / "config.local.yaml"

    cfg = {}
    if config_path.exists():
        with open(config_path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}

    # Merge local overrides
    if local_path.exists():
        with open(local_path, encoding="utf-8") as f:
            local = yaml.safe_load(f) or {}
        _deep_merge(cfg, local)

    _config = cfg
    return _config


def _deep_merge(base: dict, override: dict):
    """Merge override into base recursively."""
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


# --- Environment variables ---

def get_bot_token() -> str:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is required")
    return token


def get_owner_id() -> int:
    owner = os.environ.get("TELEGRAM_OWNER_ID", "")
    if not owner:
        raise RuntimeError("TELEGRAM_OWNER_ID environment variable is required")
    return int(owner)


def get_vault_path() -> Path:
    """Get vault root path. On VPS: from env var. Locally: auto-detect."""
    vault = os.environ.get("VAULT_PATH", "")
    if vault:
        return Path(vault)
    # Fallback: vault root is 4 levels up from this file
    # telegram_bot/config.py -> telegram_bot/ -> Scripts/ -> 99_Meta/ -> vault root
    return Path(__file__).resolve().parent.parent.parent.parent


def get_expenses_dir() -> Path:
    cfg = get_config()
    expenses_path = cfg.get("expenses", {}).get("directory", "20_Areas/Personal/Expenses")
    return get_vault_path() / expenses_path
