from __future__ import annotations

import json
import os
import socket
import struct
import threading
from typing import Callable

from .launcher import Result, _score

SOCK = os.path.expanduser("~/.cache/ai-spotlight/tabs.sock")


def tabs_available() -> bool:
    return os.path.exists(SOCK)


def _send(req: dict, timeout: float = 1.5) -> dict | None:
    if not os.path.exists(SOCK):
        return None
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(SOCK)
        data = json.dumps(req).encode("utf-8")
        s.sendall(struct.pack("<I", len(data)) + data)
        raw = _recvall(s, 4)
        if not raw:
            return None
        n = struct.unpack("<I", raw)[0]
        body = _recvall(s, n)
        return json.loads(body) if body else None
    except Exception:
        return None
    finally:
        s.close()


def _recvall(s, n):
    buf = b""
    while len(buf) < n:
        try:
            chunk = s.recv(n - len(buf))
        except socket.timeout:
            return None
        if not chunk:
            return None
        buf += chunk
    return buf


def _activate(tab_id: int, window_id: int):
    _send({"cmd": "activate", "tabId": tab_id, "windowId": window_id})


def get_active_page(timeout: float = 9.0) -> dict | None:
    """Return {title, url, text} for the browser's currently active tab, or None."""
    resp = _send({"cmd": "page_text"}, timeout=timeout)
    if not resp or "page" not in resp:
        return None
    page = resp["page"]
    if not isinstance(page, dict):
        return None
    return page


def get_active_tab(timeout: float = 1.5) -> dict | None:
    """Light lookup of the active tab's {title, url} with no page-text
    injection — cheap enough to poll. Returns None if unavailable (e.g. the
    extension predates the active_tab command and hasn't been reloaded)."""
    resp = _send({"cmd": "active_tab"}, timeout=timeout)
    if not resp or not isinstance(resp.get("tab"), dict):
        return None
    return resp["tab"]


def _tab_score(query: str, title: str, url: str) -> int:
    sc = _score(query, title)
    if sc > 0:
        return sc + 50
    q = query.lower()
    if q in url.lower():
        return 180
    return 0


def search_tabs(query: str, limit: int = 6) -> list[Result]:
    query = query.strip()
    if len(query) < 2:
        return []
    resp = _send({"cmd": "list"})
    if not resp or "tabs" not in resp:
        return []
    scored = []
    for t in resp["tabs"]:
        url = t.get("url", "")
        if url.startswith(("chrome://", "chrome-extension://", "edge://", "brave://")):
            continue
        sc = _tab_score(query, t.get("title", ""), url)
        if sc <= 0:
            continue
        scored.append((sc, t))
    scored.sort(key=lambda x: x[0], reverse=True)
    out = []
    for sc, t in scored[:limit]:
        host = t.get("url", "").split("/")[2] if "://" in t.get("url", "") else t.get("url", "")
        out.append(
            Result(
                kind="tab",
                title=t.get("title") or t.get("url", "(tab)"),
                subtitle=f"Tab · {host}",
                icon_name="web-browser",
                score=380 + min(sc, 200),
                activate=(lambda tid=t["id"], wid=t["windowId"]: _activate(tid, wid)),
            )
        )
    return out


def search_tabs_async(query: str, generation: int, on_done: Callable[[int, list], None]):
    def run():
        on_done(generation, search_tabs(query))

    threading.Thread(target=run, daemon=True).start()
