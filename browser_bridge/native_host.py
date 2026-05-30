#!/usr/bin/env python3
"""Native messaging host bridging AI Spotlight (Unix socket) to the browser extension.

The browser spawns this process and keeps stdin/stdout connected via native messaging.
We also serve a Unix socket so the Spotlight app can request the tab list and activate tabs.
"""
import json
import os
import socket
import struct
import sys
import threading

SOCK = os.path.expanduser("~/.cache/ai-spotlight/tabs.sock")

_pending = {}
_pending_lock = threading.Lock()
_id = 0
_id_lock = threading.Lock()
_stdout_lock = threading.Lock()


def _send_to_ext(msg):
    data = json.dumps(msg).encode("utf-8")
    with _stdout_lock:
        sys.stdout.buffer.write(struct.pack("<I", len(data)))
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def _read_from_ext():
    while True:
        raw_len = sys.stdin.buffer.read(4)
        if len(raw_len) < 4:
            break
        n = struct.unpack("<I", raw_len)[0]
        data = sys.stdin.buffer.read(n)
        try:
            msg = json.loads(data)
        except Exception:
            continue
        rid = msg.get("id")
        with _pending_lock:
            slot = _pending.get(rid)
        if slot is not None:
            slot["result"] = msg
            slot["event"].set()
    os._exit(0)


def _request(cmd, extra, timeout=8.0):
    global _id
    with _id_lock:
        _id += 1
        rid = _id
    ev = threading.Event()
    with _pending_lock:
        _pending[rid] = {"event": ev, "result": None}
    payload = {"id": rid, "cmd": cmd}
    payload.update(extra)
    _send_to_ext(payload)
    ok = ev.wait(timeout=timeout)
    with _pending_lock:
        slot = _pending.pop(rid, None)
    if not ok or slot is None:
        return {"error": "timeout"}
    return slot["result"]


def _recvall(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def _handle_client(conn):
    try:
        raw = _recvall(conn, 4)
        if not raw:
            return
        n = struct.unpack("<I", raw)[0]
        body = _recvall(conn, n)
        req = json.loads(body)
        cmd = req.pop("cmd", None)
        resp = _request(cmd, req) if cmd else {"error": "no cmd"}
        out = json.dumps(resp or {}).encode("utf-8")
        conn.sendall(struct.pack("<I", len(out)) + out)
    except Exception:
        pass
    finally:
        conn.close()


def _socket_server():
    os.makedirs(os.path.dirname(SOCK), exist_ok=True)
    try:
        os.unlink(SOCK)
    except FileNotFoundError:
        pass
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK)
    os.chmod(SOCK, 0o600)
    srv.listen(8)
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=_handle_client, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    threading.Thread(target=_socket_server, daemon=True).start()
    _read_from_ext()
