import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk
from pathlib import Path

from . import APP_ID
from .window import SpotlightWindow


class SpotlightApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        self._window: SpotlightWindow | None = None
        self._control = None

    def do_command_line(self, command_line):
        args = command_line.get_arguments()[1:]
        self.activate()
        if "--quit" in args:
            self.quit()
            return 0
        if "--toggle" in args:
            self._toggle()
        return 0

    def do_activate(self):
        if self._window is None:
            self._load_style()
            self._window = SpotlightWindow(application=self)
            from .control import serve

            self._control = serve(self._on_control)
            # Stay resident with no visible window. Whichever process first
            # becomes the primary instance holds — so even a `--toggle` that
            # finds no daemon (and thus becomes primary itself) lives on as one.
            self.hold()

    def _on_control(self, cmd):
        if cmd == "toggle":
            self._toggle()
        elif cmd == "quit":
            self.quit()
        return False  # one-shot idle callback

    def _toggle(self):
        if self._window is None:
            self.do_activate()
        assert self._window is not None
        if self._window.get_visible():
            self._window.hide_overlay()
        else:
            self._window.show_overlay()

    def _load_style(self):
        provider = Gtk.CssProvider()
        provider.load_from_path(str(Path(__file__).parent / "style.css"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )
