from __future__ import annotations

import os

import gi


def available() -> bool:
    try:
        gi.require_version("Vte", "3.91")
        from gi.repository import Vte  # noqa: F401
        return True
    except Exception:
        return False


def make_terminal():
    """Create a Vte.Terminal running the user's shell, or return None if VTE is missing."""
    if not available():
        return None
    gi.require_version("Vte", "3.91")
    from gi.repository import Gdk, GLib, Pango, Vte

    term = Vte.Terminal()
    term.set_scrollback_lines(10000)
    term.set_cursor_blink_mode(Vte.CursorBlinkMode.ON)
    term.set_mouse_autohide(True)
    term.set_font(Pango.FontDescription("monospace 11"))
    term.set_vexpand(True)
    term.set_hexpand(True)

    def rgba(r, g, b, a=1.0):
        c = Gdk.RGBA()
        c.red, c.green, c.blue, c.alpha = r, g, b, a
        return c

    fg = rgba(0.92, 0.92, 0.94)
    bg = rgba(0.10, 0.10, 0.12, 0.0)
    palette = [
        rgba(0.18, 0.18, 0.20), rgba(0.94, 0.46, 0.46), rgba(0.55, 0.85, 0.55),
        rgba(0.95, 0.80, 0.45), rgba(0.49, 0.66, 0.99), rgba(0.78, 0.58, 0.96),
        rgba(0.45, 0.83, 0.86), rgba(0.86, 0.86, 0.88), rgba(0.40, 0.40, 0.44),
        rgba(0.98, 0.60, 0.60), rgba(0.66, 0.92, 0.66), rgba(0.99, 0.88, 0.60),
        rgba(0.62, 0.76, 1.00), rgba(0.88, 0.72, 0.99), rgba(0.60, 0.92, 0.94),
        rgba(0.98, 0.98, 1.00),
    ]
    term.set_colors(fg, bg, palette)

    shell = os.environ.get("SHELL", "/bin/bash")
    term.spawn_async(
        Vte.PtyFlags.DEFAULT,
        os.path.expanduser("~"),
        [shell],
        None,
        GLib.SpawnFlags.DEFAULT,
        None,
        None,
        -1,
        None,
        None,
    )
    return term
