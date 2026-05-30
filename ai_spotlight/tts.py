from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

import numpy as np
import sounddevice as sd

from . import config

PIPER_VOICES = [
    ("en_US-amy-medium", "Amy (US, warm)"),
    ("en_US-lessac-medium", "Lessac (US, neutral)"),
    ("en_US-ryan-high", "Ryan (US male, high)"),
    ("en_GB-alan-medium", "Alan (UK male)"),
    ("en_GB-jenny_dioco-medium", "Jenny (UK female)"),
]
DEFAULT_TTS_VOICE = "piper:en_US-amy-medium"
VOICE_DIR = Path.home() / ".local" / "share" / "ai-spotlight" / "piper-voices"

_voices_cache: dict[str, object] = {}
_voices_lock = threading.Lock()
_play_lock = threading.Lock()
_stop_flag = threading.Event()
_spd_proc: subprocess.Popen | None = None


def list_tts_voices() -> list[tuple[str, str, str]]:
    out = [(f"piper:{v}", label, "Speech (Piper)") for v, label in PIPER_VOICES]
    if shutil.which("spd-say"):
        out.append(("spd:default", "System voice (instant, robotic)", "Speech (System)"))
    return out


def current_tts_voice() -> str:
    return (
        config.load_state().get("tts_voice")
        or config.load().get("default_tts_voice")
        or DEFAULT_TTS_VOICE
    )


def save_tts_voice(voice_id: str):
    config.save_state({"tts_voice": voice_id})


def _get_piper_voice(name: str):
    with _voices_lock:
        if name in _voices_cache:
            return _voices_cache[name]
        from piper import PiperVoice
        from piper.download_voices import download_voice

        VOICE_DIR.mkdir(parents=True, exist_ok=True)
        onnx = VOICE_DIR / f"{name}.onnx"
        if not onnx.exists():
            download_voice(name, VOICE_DIR)
        voice = PiperVoice.load(onnx)
        _voices_cache[name] = voice
        return voice


def stop():
    _stop_flag.set()
    sd.stop()
    global _spd_proc
    if _spd_proc is not None and _spd_proc.poll() is None:
        subprocess.run(["spd-say", "-S"], check=False)
        _spd_proc = None


def speak_async(
    text: str,
    on_status: Callable[[str], None] | None = None,
    on_done: Callable[[str | None], None] | None = None,
    voice_id: str | None = None,
):
    if voice_id is None:
        voice_id = current_tts_voice()
    text = (text or "").strip()
    if not text:
        if on_done:
            on_done(None)
        return

    def status(m: str):
        if on_status:
            on_status(m)

    def done(err=None):
        if on_done:
            on_done(err)

    def run():
        _stop_flag.clear()
        with _play_lock:
            try:
                if voice_id.startswith("piper:"):
                    _speak_piper(voice_id[len("piper:"):], text, status)
                elif voice_id.startswith("spd:"):
                    _speak_spd(text, status)
                else:
                    raise RuntimeError(f"unknown TTS voice: {voice_id}")
                done(None)
            except Exception as e:
                try:
                    _speak_spd(text, status)
                    done(None)
                except Exception as e2:
                    done(f"{e} | system voice: {e2}")

    threading.Thread(target=run, daemon=True).start()


def _speak_piper(name: str, text: str, status):
    status("Preparing voice…")
    voice = _get_piper_voice(name)
    sr = voice.config.sample_rate
    chunks = []
    for chunk in voice.synthesize(text):
        if _stop_flag.is_set():
            return
        chunks.append(chunk.audio_int16_array)
    if not chunks or _stop_flag.is_set():
        return
    audio = np.concatenate(chunks)
    status("Speaking…")
    sd.play(audio, samplerate=sr)
    sd.wait()


def _speak_spd(text: str, status):
    if not shutil.which("spd-say"):
        raise RuntimeError("spd-say not available")
    status("Speaking…")
    global _spd_proc
    _spd_proc = subprocess.Popen(["spd-say", "-w", "-e", text])
    _spd_proc.wait()
    _spd_proc = None
