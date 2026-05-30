from __future__ import annotations

import ast
import operator
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio


@dataclass
class Result:
    kind: str  # app | action | calc | url | file | ai | window
    title: str
    subtitle: str
    icon_name: str
    score: int
    activate: Callable[[], None] | None = None
    gicon: object | None = None
    danger: bool = False
    path: str | None = None


_apps_cache: list[Gio.AppInfo] | None = None


def _apps() -> list[Gio.AppInfo]:
    global _apps_cache
    if _apps_cache is None:
        _apps_cache = [a for a in Gio.AppInfo.get_all() if a.should_show()]
    return _apps_cache


def refresh_apps():
    global _apps_cache
    _apps_cache = None


def _score(query: str, name: str) -> int:
    q, n = query.lower().strip(), name.lower()
    if not q:
        return 0
    if n == q:
        return 1000
    if n.startswith(q):
        return 600
    if any(w.startswith(q) for w in n.split()):
        return 400
    if q in n:
        return 200
    # subsequence
    it = iter(n)
    if all(c in it for c in q):
        return 60
    return 0


def _match_apps(query: str, limit: int = 6) -> list[Result]:
    out = []
    for app in _apps():
        name = app.get_display_name() or app.get_name() or ""
        sc = _score(query, name)
        if sc <= 0:
            continue
        out.append(
            Result(
                kind="app",
                title=name,
                subtitle="Application",
                icon_name="application-x-executable",
                score=sc,
                gicon=app.get_icon(),
                activate=(lambda a=app: a.launch([], None)),
            )
        )
    out.sort(key=lambda r: r.score, reverse=True)
    return out[:limit]


SYSTEM_ACTIONS = [
    ("Lock Screen", "lock screen", "system-lock-screen", ["loginctl", "lock-session"], False),
    ("Open Settings", "settings preferences", "preferences-system", ["gnome-control-center"], False),
    ("Take Screenshot", "screenshot capture screen", "applets-screenshooter", ["gnome-screenshot", "-i"], False),
    ("Suspend", "suspend sleep", "weather-clear-night", ["systemctl", "suspend"], False),
    ("Log Out", "log out logout sign out", "system-log-out", ["gnome-session-quit", "--logout"], True),
    ("Restart", "restart reboot", "system-reboot", ["systemctl", "reboot"], True),
    ("Power Off", "power off shutdown halt", "system-shutdown", ["systemctl", "poweroff"], True),
]


def _match_actions(query: str) -> list[Result]:
    import subprocess

    out = []
    for title, keywords, icon, cmd, danger in SYSTEM_ACTIONS:
        sc = max(_score(query, title), _score(query, keywords),
                 max((_score(query, w) for w in keywords.split()), default=0))
        if sc <= 0:
            continue
        out.append(
            Result(
                kind="action",
                title=title,
                subtitle="Confirm required" if danger else "System action",
                icon_name=icon,
                score=sc + 50,
                danger=danger,
                activate=(lambda c=cmd: subprocess.Popen(c)),
            )
        )
    out.sort(key=lambda r: r.score, reverse=True)
    return out


_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
    ast.USub: operator.neg, ast.UAdd: operator.pos, ast.FloorDiv: operator.floordiv,
}


def _eval(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval(node.left), _eval(node.right))
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval(node.operand))
    raise ValueError("unsupported expression")


def _try_calc(query: str) -> Result | None:
    q = query.strip()
    if not q or not any(c.isdigit() for c in q):
        return None
    if not re.fullmatch(r"[0-9+\-*/.()%^ ]+", q):
        return None
    try:
        val = _eval(ast.parse(q.replace("^", "**"), mode="eval").body)
    except Exception:
        return None
    text = str(int(val)) if isinstance(val, float) and val.is_integer() else str(val)
    return Result(
        kind="calc",
        title=f"= {text}",
        subtitle="Enter to copy result",
        icon_name="accessories-calculator",
        score=900,
    )


# Scheme URLs, or a bare host with one+ labels and a TLD (handles subdomains
# like keep.google.com), optionally followed by a path/query/fragment.
_URL_RE = re.compile(
    r"^(?:https?://\S+|(?:[a-z0-9-]+\.)+[a-z]{2,}(?:[/?#]\S*)?)$", re.I
)

# Bare names ending in one of these look like files, not domains — don't hijack
# them as URLs (e.g. report.pdf, script.js). Scheme URLs are always honored.
_FILE_EXTS = {
    "pdf", "txt", "md", "rtf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv",
    "py", "js", "ts", "jsx", "tsx", "json", "html", "css", "sh", "bash", "c", "cpp",
    "h", "hpp", "java", "rs", "go", "rb", "php", "sql", "xml", "yaml", "yml", "toml",
    "ini", "conf", "cfg", "log", "lock",
    "png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico", "tiff",
    "mp3", "mp4", "mkv", "mov", "avi", "wav", "flac", "webm",
    "zip", "tar", "gz", "tgz", "bz2", "xz", "7z", "rar", "iso", "deb", "rpm",
    "exe", "appimage", "bin", "img", "dmg", "apk",
}


def _try_url(query: str) -> Result | None:
    q = query.strip()
    if " " in q or not _URL_RE.match(q):
        return None
    has_scheme = q.lower().startswith(("http://", "https://"))
    if not has_scheme:
        host = re.split(r"[/?#]", q, maxsplit=1)[0]
        if host.rsplit(".", 1)[-1].lower() in _FILE_EXTS:
            return None
    uri = q if has_scheme else f"https://{q}"
    return Result(
        kind="url",
        title=f"Open {q}",
        subtitle="Open in browser",
        icon_name="web-browser",
        score=850,
        activate=(lambda: Gio.AppInfo.launch_default_for_uri(uri, None)),
    )


_HOME = str(Path.home())
_JUNK = ("/.cache/", "/node_modules/", "/.git/", "/.npm/", "/.local/share/Trash/",
         "/__pycache__/", "/.venv/", "/site-packages/", "/proc/", "/sys/", "/.mozilla/",
         "/.config/google-chrome/", "/snap/")


def file_search_available() -> bool:
    return shutil.which("plocate") is not None or shutil.which("locate") is not None


def _open_file(path: str):
    Gio.AppInfo.launch_default_for_uri(Path(path).as_uri(), None)


def reveal_in_folder(path: str):
    folder = str(Path(path).parent)
    try:
        subprocess.Popen(["nautilus", "--select", path])
    except Exception:
        Gio.AppInfo.launch_default_for_uri(Path(folder).as_uri(), None)


def _file_score(query: str, path: str) -> int:
    base = os.path.basename(path).lower()
    q = query.lower()
    sc = _score(query, base)
    if sc <= 0 and q in path.lower():
        sc = 40
    if sc <= 0:
        return 0
    if path.startswith(_HOME):
        sc += 60
    sc -= min(40, path.count("/") * 2)
    return sc


def search_files(query: str, limit: int = 8) -> list[Result]:
    query = query.strip()
    if len(query) < 3 or not file_search_available():
        return []
    binary = "plocate" if shutil.which("plocate") else "locate"
    try:
        proc = subprocess.run(
            [binary, "-i", "-l", "400", query],
            capture_output=True, text=True, timeout=3,
        )
    except Exception:
        return []

    home_prefix = _HOME + "/"
    scored = []
    for line in proc.stdout.splitlines():
        if not line or not line.startswith(home_prefix):
            continue
        if any(j in line for j in _JUNK):
            continue
        if not os.path.exists(line):
            continue
        sc = _file_score(query, line)
        if sc <= 0:
            continue
        scored.append((sc, line))

    scored.sort(key=lambda t: t[0], reverse=True)
    out = []
    for sc, path in scored[:limit]:
        is_dir = os.path.isdir(path)
        display = path.replace(_HOME, "~", 1)
        out.append(
            Result(
                kind="file",
                title=os.path.basename(path) or path,
                subtitle=display,
                icon_name="folder" if is_dir else "text-x-generic",
                score=300 + min(sc, 200),
                activate=(lambda p=path: _open_file(p)),
                path=path,
            )
        )
    return out


def search_files_async(query: str, generation: int, on_done: Callable[[int, list], None]):
    def run():
        results = search_files(query)
        on_done(generation, results)

    threading.Thread(target=run, daemon=True).start()


def _icon_for_app(app_id: str, wm_class: str):
    candidates = []
    if app_id:
        candidates.append(app_id if app_id.endswith(".desktop") else app_id + ".desktop")
    if wm_class:
        candidates += [wm_class + ".desktop", wm_class.lower() + ".desktop"]
    for cand in candidates:
        try:
            info = Gio.DesktopAppInfo.new(cand)
            if info is not None:
                return info.get_icon()
        except Exception:
            pass
    return None


def window_results(win_list: list[dict], query: str, limit: int = 8) -> list[Result]:
    """Build window-switch results from a prefetched window list.

    With an empty query, returns windows in most-recently-used order (the list
    is already MRU-sorted). With a query, fuzzy-matches title + app name and
    scores them above the matching app-launch entry so switching to an open
    window wins over launching a new instance.
    """
    from . import windows as _windows

    q = query.strip()
    out: list[Result] = []
    for i, w in enumerate(win_list):
        app_name = w.get("app_name") or w.get("wm_class") or ""
        title = w.get("title") or app_name or "Untitled window"
        if q:
            sc = max(_score(q, app_name), _score(q, title))
            if sc <= 0:
                continue
            score = sc + 120  # switch-to-existing beats launching a new copy
        else:
            score = 500 - i  # preserve MRU order on an empty box

        ws = w.get("ws", -1)
        if isinstance(ws, int) and ws >= 0:
            subtitle = f"{app_name} · Workspace {ws + 1}" if app_name else f"Workspace {ws + 1}"
        else:
            subtitle = app_name or "Open window"

        wid = w.get("id")
        out.append(
            Result(
                kind="window",
                title=title,
                subtitle=subtitle,
                icon_name="application-x-executable",
                score=score,
                gicon=_icon_for_app(w.get("app_id", ""), w.get("wm_class", "")),
                activate=(lambda i=wid: _windows.activate(i)),
            )
        )
    out.sort(key=lambda r: r.score, reverse=True)
    return out[:limit]


def get_results(query: str) -> list[Result]:
    query = query.strip()
    if not query:
        return []

    results: list[Result] = []
    calc = _try_calc(query)
    if calc:
        results.append(calc)
    url = _try_url(query)
    if url:
        results.append(url)
    results.extend(_match_apps(query))
    results.extend(_match_actions(query))

    results.sort(key=lambda r: r.score, reverse=True)

    words = query.split()
    looks_like_question = (
        query.endswith("?")
        or len(words) >= 4
        or query.lower().split()[0] in {"what", "why", "how", "who", "when", "where", "explain", "write", "summarize", "translate"}
    )
    ai_score = 950 if (looks_like_question or not results) else 10
    results.append(
        Result(
            kind="ai",
            title=f"Ask AI: {query}",
            subtitle="Send to the model",
            icon_name="dialog-question",
            score=ai_score,
        )
    )
    results.sort(key=lambda r: r.score, reverse=True)
    return results
