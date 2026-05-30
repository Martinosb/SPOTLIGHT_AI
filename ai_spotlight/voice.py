from __future__ import annotations

import io
import os
import tempfile
import threading
import wave
from typing import Callable

import httpx
import numpy as np
import sounddevice as sd

from . import config

SAMPLE_RATE = 16000
CHANNELS = 1
MAX_SECONDS = 60

GROQ_VOICE_MODELS = [
    ("whisper-large-v3-turbo", "Whisper v3 Turbo (fast, multilingual)"),
    ("whisper-large-v3", "Whisper v3 (best quality, multilingual)"),
    ("distil-whisper-large-v3-en", "Distil Whisper v3 (English-only, fastest)"),
]

LOCAL_VOICE_MODELS = [
    ("tiny.en", "tiny.en (~40MB, English)"),
    ("tiny", "tiny (~40MB, multilingual)"),
    ("base.en", "base.en (~140MB, English)"),
    ("base", "base (~140MB, multilingual)"),
    ("small.en", "small.en (~470MB, English)"),
]

DEFAULT_VOICE_MODEL = "groq:whisper-large-v3-turbo"


class AudioRecorder:
    def __init__(self):
        self._stream: sd.InputStream | None = None
        self._frames: list[np.ndarray] = []
        self._lock = threading.Lock()
        self._frame_count = 0

    @property
    def is_recording(self) -> bool:
        return self._stream is not None

    def start(self):
        if self._stream is not None:
            return
        with self._lock:
            self._frames = []
            self._frame_count = 0

        def cb(indata, frames, _time_info, _status):
            with self._lock:
                if self._frame_count >= MAX_SECONDS * SAMPLE_RATE:
                    return
                self._frames.append(indata.copy())
                self._frame_count += frames

        self._stream = sd.InputStream(
            samplerate=SAMPLE_RATE,
            channels=CHANNELS,
            dtype="int16",
            callback=cb,
        )
        self._stream.start()

    def stop_and_get_wav(self) -> bytes | None:
        if self._stream is None:
            return None
        try:
            self._stream.stop()
            self._stream.close()
        finally:
            self._stream = None

        with self._lock:
            if not self._frames:
                return None
            audio = np.concatenate(self._frames, axis=0)

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(audio.tobytes())
        return buf.getvalue()


def list_voice_models() -> list[tuple[str, str, str]]:
    """Return list of (model_id, label, group)."""
    out: list[tuple[str, str, str]] = []
    if config.groq_key():
        for sub, label in GROQ_VOICE_MODELS:
            out.append((f"groq:{sub}", label, "Voice (Groq cloud)"))
    for sub, label in LOCAL_VOICE_MODELS:
        out.append((f"local:{sub}", label, "Voice (Local CPU)"))
    return out


def current_voice_model() -> str:
    state_v = config.load_state().get("voice_model")
    if state_v:
        return state_v
    cfg_v = config.load().get("default_voice_model")
    if cfg_v:
        return cfg_v
    if config.groq_key():
        return DEFAULT_VOICE_MODEL
    return "local:tiny.en"


def save_voice_model(model_id: str):
    config.save_state({"voice_model": model_id})


def _transcribe_groq(wav_bytes: bytes, model: str) -> str:
    key = config.groq_key()
    if not key:
        raise RuntimeError("no Groq API key configured")
    r = httpx.post(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        data={"model": model, "response_format": "json"},
        files={"file": ("audio.wav", wav_bytes, "audio/wav")},
        timeout=httpx.Timeout(60, connect=10),
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Groq HTTP {r.status_code}: {r.text[:300]}")
    return (r.json().get("text") or "").strip()


_local_models: dict[str, object] = {}
_local_models_lock = threading.Lock()


def _get_local_model(name: str):
    with _local_models_lock:
        if name not in _local_models:
            from pywhispercpp.model import Model
            _local_models[name] = Model(name, print_realtime=False, print_progress=False)
        return _local_models[name]


def _transcribe_local(wav_bytes: bytes, model_name: str) -> str:
    model = _get_local_model(model_name)
    f = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    try:
        f.write(wav_bytes)
        f.close()
        segments = model.transcribe(f.name)
        return " ".join(s.text for s in segments).strip()
    finally:
        try:
            os.unlink(f.name)
        except OSError:
            pass


def transcribe_async(
    wav_bytes: bytes,
    on_done: Callable[[str | None, str | None], None],
    on_status: Callable[[str], None] | None = None,
    model_id: str | None = None,
    fallback: bool = True,
):
    if model_id is None:
        model_id = current_voice_model()

    def status(msg: str):
        if on_status:
            on_status(msg)

    def run_groq(sub: str):
        status("Transcribing…")
        return _transcribe_groq(wav_bytes, sub)

    def run_local(sub: str, is_fallback: bool):
        status(
            "Local fallback (first run may download model)…"
            if is_fallback
            else f"Transcribing locally ({sub})…"
        )
        return _transcribe_local(wav_bytes, sub)

    def run():
        primary_err = None
        try:
            if model_id.startswith("groq:"):
                text = run_groq(model_id[len("groq:"):])
            elif model_id.startswith("local:"):
                text = run_local(model_id[len("local:"):], is_fallback=False)
            else:
                raise RuntimeError(f"unknown voice model: {model_id}")
            on_done(text, None)
            return
        except Exception as e:
            primary_err = str(e)

        if not fallback:
            on_done(None, primary_err)
            return

        try:
            text = run_local("tiny.en", is_fallback=True)
            on_done(text, None)
        except Exception as e_local:
            on_done(None, f"Primary ({model_id}): {primary_err} | Local fallback: {e_local}")

    threading.Thread(target=run, daemon=True).start()
