#!/usr/bin/env python3
"""Claude Code PreToolUse hook for AI Spotlight agent mode.

Policy:
  - Deletions / destructive commands  -> ask the user via the Spotlight daemon (deny on error/timeout).
  - Writes/edits OUTSIDE the home dir  -> ask the user (deny on error/timeout).
  - Everything else                    -> allow (so the agent can run normally in -p mode).

The daemon shows a GUI confirmation listing exactly what will happen.
"""
import json
import os
import re
import socket
import struct
import sys

SOCK = os.path.expanduser("~/.cache/ai-spotlight/agent-perm.sock")
HOME = os.path.realpath(os.path.expanduser("~"))

DELETE_PATTERNS = [
    r"\brm\b", r"\brmdir\b", r"\bunlink\b", r"\bshred\b",
    r"\btrash(-put)?\b", r"gio\s+trash", r"find\b[^|]*-delete",
    r"find\b[^|]*-exec\s+rm", r"\bgit\s+clean\b", r"\bgit\s+rm\b",
    r"shutil\.rmtree", r"os\.remove", r"os\.unlink", r"\.unlink\(",
    r"\bmkfs\b", r"\bdd\b\s+if=", r">\s*/dev/sd", r"\bbatch\s+rm\b",
]
DELETE_RE = re.compile("|".join(DELETE_PATTERNS), re.IGNORECASE)


def _recvall(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def ask_daemon(info: dict) -> bool:
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(115)
        s.connect(SOCK)
        data = json.dumps(info).encode("utf-8")
        s.sendall(struct.pack("<I", len(data)) + data)
        raw = _recvall(s, 4)
        if not raw:
            return False
        n = struct.unpack("<I", raw)[0]
        resp = json.loads(_recvall(s, n))
        s.close()
        return bool(resp.get("allow"))
    except Exception:
        return False


def decide(tool: str, ti: dict):
    if tool == "Bash":
        cmd = ti.get("command", "") or ""
        if DELETE_RE.search(cmd):
            allow = ask_daemon({"kind": "delete", "tool": tool, "command": cmd})
            return ("allow" if allow else "deny",
                    "Approved by user" if allow else "User declined the deletion")
        return ("allow", "")
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = ti.get("file_path") or ti.get("notebook_path") or ""
        if path:
            real = os.path.realpath(path)
            if not real.startswith(HOME):
                allow = ask_daemon({"kind": "system-write", "tool": tool,
                                    "command": f"Modify system file: {real}", "files": [real]})
                return ("allow" if allow else "deny",
                        "Approved by user" if allow else "User declined modifying a system file")
        return ("allow", "")
    return ("allow", "")


def main():
    try:
        inp = json.load(sys.stdin)
    except Exception:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow",
            "permissionDecisionReason": ""}}))
        return
    tool = inp.get("tool_name", "")
    ti = inp.get("tool_input", {}) or {}
    decision, reason = decide(tool, ti)
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": decision,
        "permissionDecisionReason": reason,
    }}))


if __name__ == "__main__":
    main()
