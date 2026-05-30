"""Client for the `aiwindows@martin` GNOME Shell extension.

The extension exports `dev.martin.AiSpotlight.Windows` on GNOME Shell's
session-bus connection (well-known name `org.gnome.Shell`). We call it to
list open windows (most-recently-used first) and to activate one. If the
extension isn't installed/enabled yet (e.g. before the first logout after
install on Wayland), every call degrades gracefully to "no windows".
"""
from __future__ import annotations

import json

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gio, GLib

DEST = "org.gnome.Shell"
PATH = "/dev/martin/AiSpotlight/Windows"
IFACE = "dev.martin.AiSpotlight.Windows"

_available: bool | None = None  # None = unknown, cached after first call


def _call(method: str, params=None, timeout_ms: int = 800):
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return bus.call_sync(
        DEST, PATH, IFACE, method, params, None,
        Gio.DBusCallFlags.NONE, timeout_ms, None,
    )


def available() -> bool:
    return _available is not False


def list_windows() -> list[dict]:
    """Return open windows (MRU first), or [] if the extension is unavailable."""
    global _available
    if _available is False:
        return []
    try:
        res = _call("List")
        _available = True
        return json.loads(res.unpack()[0])
    except Exception:
        _available = False
        return []


def activate(window_id) -> bool:
    try:
        _call("Activate", GLib.Variant("(t)", (int(window_id),)))
        return True
    except Exception:
        return False
