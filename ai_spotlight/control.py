"""Lightweight control channel so the global hotkey can toggle the running
daemon without importing GTK.

The client side (`send`) uses only the stdlib `socket` module, so a
`--toggle` keypress starts a bare Python interpreter and connects in a few
milliseconds instead of importing the whole GTK/WebKit/VTE stack (~1-2s).
The server side (`serve`) runs inside the daemon and dispatches commands
onto the GTK main loop via GLib.idle_add.
"""
from __future__ import annotations

import os
import socket
import threading
from pathlib import Path

CONTROL_SOCK = Path.home() / ".cache" / "ai-spotlight" / "control.sock"


def send(cmd: str, timeout: float = 0.5) -> bool:
    """Send a one-word command to the daemon. Returns True if delivered."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(str(CONTROL_SOCK))
        s.sendall(cmd.encode("utf-8"))
        try:
            s.recv(16)
        except OSError:
            pass
        s.close()
        return True
    except OSError:
        return False


def serve(callback):
    """Start the control socket server in a background thread.

    `callback(cmd: str)` is invoked on the GTK main loop for each command.
    Returns the listening socket (kept alive by the caller).
    """
    from gi.repository import GLib

    CONTROL_SOCK.parent.mkdir(parents=True, exist_ok=True)
    try:
        CONTROL_SOCK.unlink()
    except FileNotFoundError:
        pass

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(CONTROL_SOCK))
    srv.listen(8)

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            try:
                data = conn.recv(64).decode("utf-8", "replace").strip()
                if data:
                    GLib.idle_add(callback, data)
                conn.sendall(b"ok")
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    threading.Thread(target=loop, daemon=True).start()
    return srv
