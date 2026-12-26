#!/usr/bin/env python3
"""Shared local configuration for the agk2k12 API clients.

The API key is intentionally stored once and reused by agk2llm, agk2img and
agk2video.  Client-specific environment variables and config paths are kept as
read-only compatibility fallbacks for older installations, while all new
configuration writes use the shared agk2k12 file.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional


BASE_URL = "https://llm.aigokey.com"
CONFIG_ENV = "AGK2K12_CONFIG"
API_KEY_ENV_NAMES = ("AGK2K12_API_KEY",)
DEFAULT_CONFIG_PATH = Path.home() / ".agk2k12" / "config.json"
LEGACY_CONFIG_PATHS = (
    Path.home() / ".agk2llm" / "config.json",
    Path.home() / ".agk2img" / "config.json",
    Path.home() / ".aigokey-video" / "config.json",
)


def config_path(legacy_env: Optional[str] = None) -> Path:
    """Return the shared config path, with an old client path for test/migration use."""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override).expanduser()
    if legacy_env:
        old_override = os.environ.get(legacy_env)
        if old_override:
            return Path(old_override).expanduser()
    return DEFAULT_CONFIG_PATH


def load_config(legacy_env: Optional[str] = None) -> Dict[str, Any]:
    path = config_path(legacy_env)
    if not path.exists():
        # Migrate an existing installation's first available API key lazily.
        # The caller will write it to the shared file on the next configure.
        if not os.environ.get(CONFIG_ENV) and not (legacy_env and os.environ.get(legacy_env)):
            for old_path in LEGACY_CONFIG_PATHS:
                if not old_path.exists():
                    continue
                try:
                    legacy = json.loads(old_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                if isinstance(legacy, dict) and str(legacy.get("api_key") or "").strip():
                    return {"api_key": str(legacy["api_key"]).strip()}
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"无法读取配置文件 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"配置文件 {path} 必须是 JSON 对象")
    return value


def save_config(data: Dict[str, Any], legacy_env: Optional[str] = None) -> Path:
    path = config_path(legacy_env)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    return path


def environment_api_key() -> Optional[str]:
    for name in API_KEY_ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return None


def get_api_key(config: Optional[Dict[str, Any]] = None, required: bool = True) -> Optional[str]:
    data = config if config is not None else load_config()
    value = str(data.get("api_key") or "").strip() or environment_api_key()
    if required and not value:
        raise ValueError(
            "未配置 API key。请运行 `python scripts/agk2k12.py configure --prompt-key` 设置一次，"
            "或设置 AGK2K12_API_KEY。"
        )
    return value or None


def endpoint(path: str) -> str:
    return f"{BASE_URL.rstrip('/')}/{path.lstrip('/')}"

