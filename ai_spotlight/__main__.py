import sys


def main():
    args = sys.argv[1:]

    # Fast path: forward toggle/quit to the running daemon over a Unix socket
    # WITHOUT importing GTK. This is what the global hotkey hits, so it must
    # stay featherweight (a bare interpreter + stdlib socket = a few ms).
    if "--toggle" in args or "--quit" in args:
        from .control import send

        cmd = "toggle" if "--toggle" in args else "quit"
        if send(cmd):
            return 0
        if cmd == "quit":
            return 0
        # Daemon isn't running yet and we were asked to toggle: fall through
        # to start it (this process becomes the resident daemon + shows up).

    # Heavy path: actually bring up the GTK application.
    from .app import SpotlightApp

    flag = "--daemon"
    if "--toggle" in args:
        flag = "--toggle"
    elif "--quit" in args:
        flag = "--quit"
    app = SpotlightApp()
    return app.run([sys.argv[0], flag])


if __name__ == "__main__":
    raise SystemExit(main())
