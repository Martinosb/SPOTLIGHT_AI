from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Callable

import httpx

from . import config

CLAUDE_ALIASES = [
    ("default", "Claude Code (default)"),
    ("opus", "Claude Opus"),
    ("sonnet", "Claude Sonnet"),
    ("haiku", "Claude Haiku"),
]
# Keep the chat model sandboxed (no file/shell access) but allow it to reach
# the web — WebSearch/WebFetch are deliberately NOT disabled here.
_CLAUDE_NO_TOOLS = [
    "Bash", "Edit", "Write", "Read", "Grep", "Glob",
    "NotebookEdit", "Task",
]

OLLAMA_URL = "http://localhost:11434"
GROQ_URL = "https://api.groq.com/openai/v1"
GROQ_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "openai/gpt-oss-20b",
    "qwen/qwen3-32b",
]

SYSTEM_PROMPT = (
    "You are a fast, helpful assistant invoked from a Spotlight-style overlay. "
    "Answer concisely in Markdown. Use fenced code blocks for code."
)


class BackendError(Exception):
    pass


class Backend:
    id: str = ""

    def stream(self, history, on_chunk, on_done):
        raise NotImplementedError


class GroqBackend(Backend):
    def __init__(self, model: str):
        self.id = f"groq:{model}"
        self.model = model
        self.api_key = config.groq_key()

    def stream(self, history, on_chunk, on_done):
        if not self.api_key:
            on_done("No Groq API key. Set groq_api_key in ~/.config/ai-spotlight/config.toml.")
            return

        def run():
            from . import context
            sys_prompt = SYSTEM_PROMPT
            pre = context.chat_preamble(for_cloud=True)
            if pre:
                sys_prompt = SYSTEM_PROMPT + "\n\n" + pre
            messages = [{"role": "system", "content": sys_prompt}] + history
            payload = {"model": self.model, "messages": messages, "stream": True}
            try:
                with httpx.stream(
                    "POST",
                    f"{GROQ_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=payload,
                    timeout=httpx.Timeout(120, connect=10),
                ) as r:
                    if r.status_code >= 400:
                        body = r.read().decode("utf-8", "replace")
                        raise BackendError(f"Groq HTTP {r.status_code}: {body[:300]}")
                    for line in r.iter_lines():
                        if not line or not line.startswith("data: "):
                            continue
                        data = line[6:]
                        if data == "[DONE]":
                            break
                        try:
                            obj = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        delta = obj["choices"][0]["delta"].get("content")
                        if delta:
                            on_chunk(delta)
                on_done()
            except Exception as e:
                on_done(str(e))

        threading.Thread(target=run, daemon=True).start()


class OllamaBackend(Backend):
    def __init__(self, model: str):
        self.id = f"ollama:{model}"
        self.model = model

    def stream(self, history, on_chunk, on_done):
        def run():
            from . import context
            sys_prompt = SYSTEM_PROMPT
            pre = context.chat_preamble(for_cloud=False)  # local model: always allowed
            if pre:
                sys_prompt = SYSTEM_PROMPT + "\n\n" + pre
            messages = [{"role": "system", "content": sys_prompt}] + history
            payload = {
                "model": self.model,
                "messages": messages,
                "stream": True,
                "keep_alive": "30m",
            }
            try:
                with httpx.stream(
                    "POST",
                    f"{OLLAMA_URL}/api/chat",
                    json=payload,
                    timeout=httpx.Timeout(300, connect=5),
                ) as r:
                    if r.status_code >= 400:
                        body = r.read().decode("utf-8", "replace")
                        raise BackendError(f"Ollama HTTP {r.status_code}: {body[:300]}")
                    for line in r.iter_lines():
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        content = obj.get("message", {}).get("content")
                        if content:
                            on_chunk(content)
                        if obj.get("done"):
                            break
                on_done()
            except Exception as e:
                on_done(str(e))

        threading.Thread(target=run, daemon=True).start()


_ollama_cache: tuple[float, list[str]] | None = None
_OLLAMA_TTL = 30.0


def claude_bin() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "claude"
    return str(fallback) if fallback.exists() else None


class ClaudeCodeBackend(Backend):
    def __init__(self, alias: str, session_id: str, first: bool):
        self.id = f"claude:{alias}"
        self.alias = alias
        self.session_id = session_id
        self.first = first

    def stream(self, prompt: str, on_chunk, on_done):
        binary = claude_bin()
        if not binary:
            on_done("claude CLI not found on PATH")
            return

        def run():
            full_prompt = prompt
            if self.first:
                from . import context
                pre = context.chat_preamble(for_cloud=True)
                if pre:
                    full_prompt = pre + "\n\n---\n\n" + prompt
            cmd = [
                binary, "-p", full_prompt,
                "--output-format", "stream-json",
                "--include-partial-messages", "--verbose",
                "--disallowedTools", *_CLAUDE_NO_TOOLS,
            ]
            if self.alias != "default":
                cmd += ["--model", self.alias]
            if self.first:
                cmd += ["--session-id", self.session_id]
            else:
                cmd += ["--resume", self.session_id]

            got_text = False
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=str(Path.home()),
                    env={**os.environ},
                )
            except Exception as e:
                on_done(str(e))
                return

            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "stream_event":
                    ev = obj.get("event", {})
                    if ev.get("type") == "content_block_delta":
                        delta = ev.get("delta", {})
                        if delta.get("type") == "text_delta":
                            txt = delta.get("text", "")
                            if txt:
                                got_text = True
                                on_chunk(txt)
                elif obj.get("type") == "result" and not got_text:
                    txt = obj.get("result") or ""
                    if txt:
                        got_text = True
                        on_chunk(txt)

            proc.wait()
            if proc.returncode != 0 and not got_text:
                err = proc.stderr.read()[:300] if proc.stderr else f"exit {proc.returncode}"
                on_done(err or f"claude exited {proc.returncode}")
            else:
                on_done()

        threading.Thread(target=run, daemon=True).start()


def agy_bin() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "agy"
    return str(fallback) if fallback.exists() else None


class AntigravityBackend(Backend):
    """Chat via the Antigravity CLI (`agy`).

    Plain `--print` mode behaves as a well-mannered single-shot responder; `-c`
    continues the most recent conversation for follow-up turns. We deliberately
    do NOT pass --dangerously-skip-permissions: with that flag agy stops being a
    chat model and turns into an autonomous agent that will edit files on its
    own. Output is plain text on stdout (no JSON stream), streamed line by line.
    """

    def __init__(self, first: bool):
        self.id = "antigravity:default"
        self.first = first

    def stream(self, prompt: str, on_chunk, on_done):
        binary = agy_bin()
        if not binary:
            on_done("agy CLI not found on PATH")
            return

        def run():
            full_prompt = prompt
            cmd = [binary, "--print"]
            if not self.first:
                cmd.append("-c")  # continue the previous turn
            else:
                from . import context
                pre = context.chat_preamble(for_cloud=True)
                if pre:
                    full_prompt = pre + "\n\n---\n\n" + prompt
            cmd.append(full_prompt)

            got_text = False
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=str(Path.home()),
                    env={**os.environ},
                )
            except Exception as e:
                on_done(str(e))
                return

            for line in proc.stdout:
                if line:
                    got_text = True
                    on_chunk(line)

            proc.wait()
            if proc.returncode != 0 and not got_text:
                err = proc.stderr.read()[:300] if proc.stderr else f"exit {proc.returncode}"
                on_done(err or f"agy exited {proc.returncode}")
            else:
                on_done()

        threading.Thread(target=run, daemon=True).start()


def list_ollama_models() -> list[str]:
    global _ollama_cache
    import time

    now = time.monotonic()
    if _ollama_cache is not None and now - _ollama_cache[0] < _OLLAMA_TTL:
        return _ollama_cache[1]
    try:
        r = httpx.get(f"{OLLAMA_URL}/api/tags", timeout=1.0)
        r.raise_for_status()
        models = sorted(m["name"] for m in r.json().get("models", []))
    except Exception:
        models = _ollama_cache[1] if _ollama_cache else []
    _ollama_cache = (now, models)
    return models


def list_available_models() -> list[tuple[str, str, str]]:
    """Return list of (model_id, label, group) sorted by group then label."""
    out: list[tuple[str, str, str]] = []
    if claude_bin():
        for alias, label in CLAUDE_ALIASES:
            out.append((f"claude:{alias}", label, "Claude Code"))
    if agy_bin():
        out.append(("antigravity:default", "Antigravity (Gemini)", "Antigravity"))
    if config.groq_key():
        for m in GROQ_MODELS:
            out.append((f"groq:{m}", m, "Groq (cloud)"))
    for m in list_ollama_models():
        out.append((f"ollama:{m}", m, "Local (Ollama)"))
    return out


def _groq_complete(prompt: str, system: str | None, model: str, timeout: float) -> str:
    key = config.groq_key()
    if not key:
        raise BackendError("no groq key")
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    r = httpx.post(
        f"{GROQ_URL}/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": model, "messages": messages, "stream": False},
        timeout=httpx.Timeout(timeout, connect=10),
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"].get("content") or ""


def _ollama_complete(prompt: str, system: str | None, timeout: float) -> str:
    models = list_ollama_models()
    if not models:
        raise BackendError("no ollama models")
    model = next((m for m in ("gemma3:1b", "gemma3:270m") if m in models), models[0])
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    r = httpx.post(
        f"{OLLAMA_URL}/api/chat",
        json={"model": model, "messages": messages, "stream": False, "keep_alive": "30m"},
        timeout=httpx.Timeout(timeout, connect=5),
    )
    r.raise_for_status()
    return r.json().get("message", {}).get("content", "")


def oneshot_local(prompt: str, system: str | None = None, timeout: float = 30) -> str:
    """Local-only completion (Ollama). Used for processing private data — e.g.
    extracting personal facts into memory — so it never leaves the machine.
    Returns "" if no local model is available."""
    try:
        return _ollama_complete(prompt, system, timeout)
    except Exception:
        return ""


def oneshot(prompt: str, system: str | None = None, fast: bool = True, timeout: float = 30) -> str:
    """Blocking single-turn completion for internal use (focus judging,
    reports). Prefers a fast cloud model (Groq), falls back to local Ollama.
    `fast` picks a small/cheap model; otherwise a stronger one. Returns "" on
    total failure rather than raising, so callers can degrade quietly."""
    if config.groq_key():
        model = GROQ_MODELS[1] if fast else GROQ_MODELS[0]
        try:
            return _groq_complete(prompt, system, model, timeout)
        except Exception:
            pass
    try:
        return _ollama_complete(prompt, system, timeout)
    except Exception:
        return ""


def make_backend(model_id: str) -> Backend:
    if model_id.startswith("groq:"):
        return GroqBackend(model_id[len("groq:"):])
    if model_id.startswith("ollama:"):
        return OllamaBackend(model_id[len("ollama:"):])
    raise BackendError(f"Unknown model id: {model_id}")


def default_model_id() -> str:
    state_model = config.load_state().get("model")
    if state_model:
        return state_model
    cfg_model = config.load().get("default_model")
    if cfg_model:
        return cfg_model
    if list_ollama_models():
        models = list_ollama_models()
        if "gemma3:270m" in models:
            return "ollama:gemma3:270m"
        return f"ollama:{models[0]}"
    if config.groq_key():
        return f"groq:{GROQ_MODELS[0]}"
    return "ollama:gemma3:270m"


class ChatRouter:
    def __init__(self):
        self._history: list[dict] = []
        self._model_id = default_model_id()
        self._lock = threading.Lock()
        self._claude_session: str | None = None
        self._agy_started = False

    @property
    def model_id(self) -> str:
        return self._model_id

    def set_model(self, model_id: str):
        with self._lock:
            self._model_id = model_id
        config.save_state({"model": model_id})

    def reset(self):
        with self._lock:
            self._history = []
            self._claude_session = None
            self._agy_started = False

    def stream(self, prompt: str, on_chunk, on_done):
        with self._lock:
            self._history.append({"role": "user", "content": prompt})

            if self._model_id.startswith("claude:"):
                alias = self._model_id.split(":", 1)[1]
                first = self._claude_session is None
                if first:
                    self._claude_session = str(uuid.uuid4())
                backend = ClaudeCodeBackend(alias, self._claude_session, first)
                cli_mode = True
            elif self._model_id.startswith("antigravity:"):
                backend = AntigravityBackend(not self._agy_started)
                self._agy_started = True
                cli_mode = True
            else:
                history_snapshot = list(self._history)
                backend = make_backend(self._model_id)
                cli_mode = False

        acc: list[str] = []

        def chunk_wrap(c: str):
            acc.append(c)
            on_chunk(c)

        def done_wrap(err=None):
            if not err:
                with self._lock:
                    self._history.append({"role": "assistant", "content": "".join(acc)})
                # Learn durable facts about the user from what they said (local model).
                from . import memory
                memory.extract_async(prompt)
            on_done(err)

        if cli_mode:
            backend.stream(prompt, chunk_wrap, done_wrap)
        else:
            backend.stream(history_snapshot, chunk_wrap, done_wrap)
