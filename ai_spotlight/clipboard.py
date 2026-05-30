"""Clipboard history manager.

Watches the system clipboard and keeps the last MAX_ITEMS copies (text +
images) so they can be re-pasted from Spotlight. Designed so history size does
not degrade performance:

  * In memory we hold only light metadata per entry — a short preview, a hash,
    a timestamp, image dimensions, and on-disk file references. The actual
    payloads (full text, full image) live on disk and are loaded lazily, only
    when an entry is pasted back. 100 large screenshots therefore cost a few KB
    of RAM, not hundreds of MB.
  * Each image gets a small thumbnail generated once at capture; result rows
    render the thumbnail, never the full-resolution image.
  * A fixed ring buffer (MAX_ITEMS) bounds both RAM and disk; eviction deletes
    the oldest entry's files. Re-copying an existing item just moves it to the
    front (dedup by content hash) rather than storing a duplicate.
  * The only heavy I/O — writing image PNGs/thumbnails — runs off the main
    thread so capturing a copy never blocks the UI.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, GObject

CLIP_DIR = Path.home() / ".cache" / "ai-spotlight" / "clipboard"
INDEX = CLIP_DIR / "index.json"
MAX_ITEMS = 100
INLINE_TEXT_MAX = 16384  # bigger text payloads are spilled to disk
THUMB_PX = 96
PREVIEW_CHARS = 140


@dataclass
class ClipEntry:
    id: str
    kind: str  # "text" | "image"
    ts: float
    hash: str
    preview: str
    text: str | None = None          # inline payload for small text
    payload_file: str | None = None  # basename of spilled large-text file
    image_file: str | None = None    # basename of full PNG
    thumb_file: str | None = None     # basename of 96px thumbnail
    w: int = 0
    h: int = 0
    nbytes: int = 0

    def load_text(self) -> str:
        if self.text is not None:
            return self.text
        if self.payload_file:
            try:
                return (CLIP_DIR / self.payload_file).read_text("utf-8", "replace")
            except OSError:
                return ""
        return ""

    def files(self) -> list[Path]:
        return [CLIP_DIR / f for f in (self.payload_file, self.image_file, self.thumb_file) if f]

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "ClipEntry":
        return cls(**{k: d.get(k) for k in cls.__dataclass_fields__ if k in d})


def _ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def _preview(text: str) -> str:
    line = " ".join(text.split())
    return line[:PREVIEW_CHARS] + ("…" if len(line) > PREVIEW_CHARS else "")


class ClipboardManager:
    def __init__(self):
        self._entries: list[ClipEntry] = []
        self._clipboard: Gdk.Clipboard | None = None
        self._suppress: str | None = None  # hash we just set ourselves; ignore its echo
        CLIP_DIR.mkdir(parents=True, exist_ok=True)
        self._load()

    # ---- lifecycle ----------------------------------------------------------
    def start(self):
        disp = Gdk.Display.get_default()
        if disp is None:
            return
        self._clipboard = disp.get_clipboard()
        self._clipboard.connect("changed", self._on_changed)

    def _load(self):
        try:
            data = json.loads(INDEX.read_text("utf-8"))
        except (OSError, ValueError):
            return
        for d in data[:MAX_ITEMS]:
            try:
                e = ClipEntry.from_dict(d)
            except TypeError:
                continue
            # Drop entries whose on-disk payload vanished (cache cleared).
            if any(not f.exists() for f in e.files()):
                continue
            self._entries.append(e)

    def _save_index(self):
        try:
            INDEX.write_text(json.dumps([e.to_dict() for e in self._entries]), "utf-8")
        except OSError:
            pass

    # ---- capture ------------------------------------------------------------
    def _on_changed(self, clipboard):
        formats = clipboard.get_formats()
        if formats is None:
            return
        mimes = formats.get_mime_types() or []
        # Respect password managers that flag their clipboard contents as secret.
        if "x-kde-passwordManagerHint" in mimes:
            return
        has_image = formats.contain_gtype(Gdk.Texture) or any(
            m.startswith("image/") for m in mimes
        )
        has_text = formats.contain_gtype(GObject.TYPE_STRING) or any(
            m.startswith("text/") for m in mimes
        )
        if has_image:
            clipboard.read_texture_async(None, self._on_texture)
        elif has_text:
            clipboard.read_text_async(None, self._on_text)

    def _on_text(self, clipboard, result):
        try:
            text = clipboard.read_text_finish(result)
        except GLib.Error:
            return
        if not text or not text.strip():
            return
        h = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        if self._dedup(h):
            return
        entry = ClipEntry(
            id=h[:16], kind="text", ts=time.time(), hash=h,
            preview=_preview(text), nbytes=len(text.encode("utf-8", "replace")),
        )
        if len(text) <= INLINE_TEXT_MAX:
            entry.text = text
        else:
            entry.payload_file = entry.id + ".txt"
            self._io(lambda: (CLIP_DIR / entry.payload_file).write_text(text, "utf-8"))
        self._insert(entry)

    def _on_texture(self, clipboard, result):
        try:
            texture = clipboard.read_texture_finish(result)
        except GLib.Error:
            texture = None
        if texture is None:
            return
        try:
            png = texture.save_to_png_bytes().get_data()
        except Exception:
            return
        h = hashlib.sha256(png).hexdigest()
        if self._dedup(h):
            return
        entry = ClipEntry(
            id=h[:16], kind="image", ts=time.time(), hash=h,
            preview="Image", w=texture.get_width(), h=texture.get_height(),
            nbytes=len(png), image_file=h[:16] + ".png", thumb_file=h[:16] + ".thumb.png",
        )
        self._io(lambda: self._write_image(entry, png))
        self._insert(entry)

    def _write_image(self, entry: ClipEntry, png: bytes):
        full = CLIP_DIR / entry.image_file
        try:
            full.write_bytes(png)
            pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(full), THUMB_PX, THUMB_PX, True)
            pb.savev(str(CLIP_DIR / entry.thumb_file), "png", [], [])
        except Exception:
            pass

    # ---- list maintenance (main thread) -------------------------------------
    def _dedup(self, h: str) -> bool:
        """If h is the echo of our own set, or already the newest entry, ignore.
        If it exists deeper in history, promote it to the front. Returns True
        when the caller should stop (no new entry needed)."""
        if h == self._suppress:
            self._suppress = None
            return True
        if self._entries and self._entries[0].hash == h:
            return True
        for i, e in enumerate(self._entries):
            if e.hash == h:
                e.ts = time.time()
                self._entries.insert(0, self._entries.pop(i))
                self._save_index()
                return True
        return False

    def _insert(self, entry: ClipEntry):
        self._entries.insert(0, entry)
        while len(self._entries) > MAX_ITEMS:
            old = self._entries.pop()
            for f in old.files():
                try:
                    f.unlink()
                except OSError:
                    pass
        self._save_index()

    @staticmethod
    def _io(fn):
        t = threading.Thread(target=fn, daemon=True)
        t.start()

    # ---- query / paste ------------------------------------------------------
    def history(self, query: str = "", limit: int = 12) -> list[ClipEntry]:
        q = query.strip().lower()
        out = []
        for e in self._entries:
            if q:
                hay = e.preview.lower()
                if e.kind == "text" and e.text:
                    hay = e.text.lower()
                if q not in hay and not (e.kind == "image" and q in "image"):
                    continue
            out.append(e)
            if len(out) >= limit:
                break
        return out

    def set_clipboard(self, entry: ClipEntry) -> bool:
        cb = self._clipboard or Gdk.Display.get_default().get_clipboard()
        if cb is None:
            return False
        self._suppress = entry.hash
        try:
            if entry.kind == "text":
                cb.set(entry.load_text())
            else:
                path = str(CLIP_DIR / entry.image_file)
                texture = Gdk.Texture.new_from_filename(path)
                val = GObject.Value(Gdk.Texture)
                val.set_object(texture)
                provs = [Gdk.ContentProvider.new_for_value(val)]
                ok, data = GLib.file_get_contents(path)
                if ok:
                    provs.append(
                        Gdk.ContentProvider.new_for_bytes("image/png", GLib.Bytes.new(data))
                    )
                cb.set_content(Gdk.ContentProvider.new_union(provs))
        except Exception:
            self._suppress = None
            return False
        self._dedup(entry.hash)  # bump to front
        return True


def clipboard_results(manager: ClipboardManager, query: str = "", limit: int = 12) -> list:
    """Build launcher Results for the clipboard history (newest first)."""
    from .launcher import Result
    from gi.repository import Gio

    out = []
    for i, e in enumerate(manager.history(query, limit)):
        if e.kind == "text":
            n = e.nbytes
            size = f"{n} chars" if n < 1024 else f"{n // 1024} KB"
            subtitle = f"Text · {size} · {_ago(e.ts)}"
            icon_name = "edit-paste"
            gicon = None
        else:
            subtitle = f"Image · {e.w}×{e.h} · {_ago(e.ts)}"
            icon_name = "image-x-generic"
            gicon = None
            if e.thumb_file and (CLIP_DIR / e.thumb_file).exists():
                gicon = Gio.FileIcon.new(Gio.File.new_for_path(str(CLIP_DIR / e.thumb_file)))
        out.append(
            Result(
                kind="clip",
                title=e.preview or "(clipboard item)",
                subtitle=subtitle,
                icon_name=icon_name,
                score=600 - i,
                gicon=gicon,
                activate=(lambda en=e: manager.set_clipboard(en)),
            )
        )
    return out
