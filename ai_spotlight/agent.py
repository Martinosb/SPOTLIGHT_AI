from __future__ import annotations

import json
import os
import socket
import struct
import subprocess
import threading
from pathlib import Path
from typing import Callable

from .llm import claude_bin

PERM_SOCK = os.path.expanduser("~/.cache/ai-spotlight/agent-perm.sock")
SETTINGS_PATH = os.path.expanduser("~/.config/ai-spotlight/agent-settings.json")
GUARD_PATH = str(Path(__file__).resolve().parent.parent / "agent_guard.py")

AGENT_SYSTEM = (
    "You are an agent embedded in a desktop Spotlight launcher with access to the user's "
    "system. You can read files anywhere, search, run commands, and edit files. "
    "You must NEVER delete files or run destructive commands without the user's explicit "
    "confirmation (the system will prompt them). Prefer safe, reversible actions. "
    "Be concise; explain what you did."
)


def ensure_setup():
    """Make the guard executable and write the Claude settings that register the hook."""
    try:
        os.chmod(GUARD_PATH, 0o755)
    except OSError:
        pass
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    settings = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
                    "hooks": [{"type": "command", "command": GUARD_PATH, "timeout": 120}],
                }
            ]
        }
    }
    Path(SETTINGS_PATH).write_text(json.dumps(settings, indent=2))


# ----------------------------------------------------------------------------
# Permission server: the guard hook connects here; we ask the GUI and reply.
# ----------------------------------------------------------------------------
class PermissionServer:
    def __init__(self, ask: Callable[[dict], bool]):
        self._ask = ask

    def start(self):
        os.makedirs(os.path.dirname(PERM_SOCK), exist_ok=True)
        try:
            os.unlink(PERM_SOCK)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(PERM_SOCK)
        os.chmod(PERM_SOCK, 0o600)
        srv.listen(8)
        threading.Thread(target=self._loop, args=(srv,), daemon=True).start()

    def _loop(self, srv):
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            raw = self._recvall(conn, 4)
            if not raw:
                return
            n = struct.unpack("<I", raw)[0]
            info = json.loads(self._recvall(conn, n))
            allow = bool(self._ask(info))
            out = json.dumps({"allow": allow}).encode("utf-8")
            conn.sendall(struct.pack("<I", len(out)) + out)
        except Exception:
            pass
        finally:
            conn.close()

    @staticmethod
    def _recvall(sock, n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                return None
            buf += chunk
        return buf


# ----------------------------------------------------------------------------
# Agent backend: runs Claude Code with tools, parses the event stream.
# ----------------------------------------------------------------------------
def _tool_label(name: str, ti: dict) -> tuple[str, str]:
    def short(s, n=80):
        s = " ".join((s or "").split())
        return s if len(s) <= n else s[: n - 1] + "…"

    if name == "Bash":
        return "bash", "Running: " + short(ti.get("command", ""))
    if name in ("Edit", "Write", "MultiEdit"):
        return "edit", "Editing: " + short(ti.get("file_path", ""))
    if name == "NotebookEdit":
        return "edit", "Editing: " + short(ti.get("notebook_path", ""))
    if name == "Read":
        return "read", "Reading: " + short(ti.get("file_path", ""))
    if name == "Grep":
        return "search", "Searching: " + short(ti.get("pattern", ""))
    if name == "Glob":
        return "search", "Finding: " + short(ti.get("pattern", ""))
    if name == "WebFetch":
        return "web", "Fetching: " + short(ti.get("url", ""))
    if name == "WebSearch":
        return "web", "Web search: " + short(ti.get("query", ""))
    if name == "Task":
        return "task", "Subtask: " + short(ti.get("description", ""))
    return "tool", name


class ClaudeAgentBackend:
    def __init__(self, alias: str, session_id: str, first: bool):
        self.alias = alias
        self.session_id = session_id
        self.first = first
        self._proc: subprocess.Popen | None = None
        self._stopped = False

    def stop(self):
        self._stopped = True
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def run(self, prompt, on_event, on_done):
        binary = claude_bin()
        if not binary:
            on_done("claude CLI not found")
            return
        ensure_setup()

        def worker():
            cmd = [
                binary, "-p", prompt,
                "--output-format", "stream-json",
                "--include-partial-messages", "--verbose",
                "--permission-mode", "acceptEdits",
                "--add-dir", "/",
                "--settings", SETTINGS_PATH,
                "--append-system-prompt", AGENT_SYSTEM,
            ]
            if self.alias != "default":
                cmd += ["--model", self.alias]
            cmd += (["--session-id", self.session_id] if self.first
                    else ["--resume", self.session_id])

            try:
                self._proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, cwd=str(Path.home()), env={**os.environ},
                )
            except Exception as e:
                on_done(str(e))
                return

            got_text = False
            for line in self._proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                typ = obj.get("type")
                if typ == "stream_event":
                    ev = obj.get("event", {})
                    if ev.get("type") == "content_block_delta":
                        d = ev.get("delta", {})
                        if d.get("type") == "text_delta" and d.get("text"):
                            got_text = True
                            on_event({"t": "text", "text": d["text"]})
                elif typ == "assistant":
                    for block in obj.get("message", {}).get("content", []):
                        if block.get("type") == "tool_use":
                            kind, label = _tool_label(block.get("name", ""), block.get("input", {}))
                            on_event({"t": "tool", "kind": kind, "label": label})
                elif typ == "result":
                    if not got_text and obj.get("result"):
                        on_event({"t": "text", "text": obj["result"]})

            self._proc.wait()
            if self._stopped:
                on_done("stopped")
            elif self._proc.returncode not in (0, None) and not got_text:
                err = (self._proc.stderr.read()[:300] if self._proc.stderr else "")
                on_done(err or f"claude exited {self._proc.returncode}")
            else:
                on_done(None)

        threading.Thread(target=worker, daemon=True).start()
