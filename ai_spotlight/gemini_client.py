from __future__ import annotations

import threading

from . import config


class GeminiVoiceClient:
    """Thin wrapper around google-genai, used only for audio transcription."""

    def __init__(self):
        self._client = None
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if self._client is not None:
                return self._client
            key = config.gemini_key()
            if not key:
                raise RuntimeError(
                    "No Gemini API key. Set gemini_api_key in "
                    "~/.config/ai-spotlight/config.toml or export GEMINI_API_KEY."
                )
            from google import genai
            self._client = genai.Client(api_key=key)
            return self._client
