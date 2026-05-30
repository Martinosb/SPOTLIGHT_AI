from __future__ import annotations

import os
import tomllib
from pathlib import Path

CONFIG_PATH = Path.home() / ".config" / "ai-spotlight" / "config.toml"
STATE_PATH = Path.home() / ".config" / "ai-spotlight" / "state.toml"


def load() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, "rb") as f:
        return tomllib.load(f)


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    with open(STATE_PATH, "rb") as f:
        return tomllib.load(f)


def save_state(updates: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    merged = load_state()
    merged.update(updates)
    lines = []
    for k, v in merged.items():
        if isinstance(v, str):
            lines.append(f'{k} = "{v}"')
        elif isinstance(v, bool):
            lines.append(f"{k} = {'true' if v else 'false'}")
        else:
            lines.append(f"{k} = {v}")
    STATE_PATH.write_text("\n".join(lines) + "\n")


def user_identity() -> dict:
    """Name + email addresses that belong to the user (from the [identity]
    table in config.toml). Empty dict if not set."""
    return load().get("identity", {}) or {}


def watch_enabled() -> bool:
    """Whether the ambient focus guardian watches from login (default on).
    Toggled live via `watch on` / `watch off`, persisted in state."""
    st = load_state()
    if "watch_enabled" in st:
        return bool(st.get("watch_enabled"))
    return bool((load().get("watch", {}) or {}).get("enabled", True))


def gemini_key() -> str:
    return load().get("gemini_api_key") or load().get("api_key") or os.environ.get("GEMINI_API_KEY", "")


def groq_key() -> str:
    return load().get("groq_api_key", "") or os.environ.get("GROQ_API_KEY", "")
