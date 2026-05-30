import json
import threading
import uuid

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, WebKit

from . import agent, browser, clipboard, config, dashboard, focus, launcher, proactive, tasks, terminal, tts, windows
from .agent import ClaudeAgentBackend, PermissionServer
from .llm import ChatRouter, list_available_models
from .render import PAGE_HTML, render_markdown
from .voice import (
    AudioRecorder,
    current_voice_model,
    list_voice_models,
    save_voice_model,
    transcribe_async,
)


WINDOW_WIDTH = 720
INPUT_HEIGHT = 64
RESPONSE_MIN_HEIGHT = 340
RESPONSE_MAX_HEIGHT = 540
RENDER_INTERVAL_MS = 80
REC_TICK_MS = 100

# Gradient "intelligence" rim. The glow lives INSIDE the glass (inset shadow),
# so the window stays exactly card-sized (GLOW_MARGIN = 0) and blur-my-shell
# frames it with no phantom border. A timer breathes the rim between dim/peak
# (slow when idle, a touch quicker while the AI thinks).
GLOW_MARGIN = 0
GLOW_IDLE_MS = 1600
GLOW_BUSY_MS = 850


class SpotlightWindow(Adw.ApplicationWindow):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_default_size(WINDOW_WIDTH + 2 * GLOW_MARGIN, -1)
        self.set_title("AI Spotlight")
        self.add_css_class("spotlight-root")

        self._card = None
        self._glow_timer_id: int | None = None
        self._glow_active = False
        self._glow_busy = False
        self._glow_on = False

        self._router = ChatRouter()
        self._md_buffer = ""
        self._streaming = False
        self._dirty = False
        self._render_timer_id: int | None = None
        self._page_ready = False

        self._recorder = AudioRecorder()
        self._rec_timer_id: int | None = None
        self._rec_seconds = 0
        self._transcribing = False
        self._saved_placeholder = "Ask anything…"
        self._query_gen = 0
        self._agent_session: str | None = None
        self._agent_backend: ClaudeAgentBackend | None = None

        self._clipboard_mgr = clipboard.ClipboardManager()
        try:
            self._clipboard_mgr.start()
        except Exception:
            pass

        self._tasks = tasks.TaskManager(
            nudge_fn=lambda payload: GLib.idle_add(self._task_nudge, payload)
        )
        self._guardian = focus.FocusGuardian(
            nudge_fn=lambda info: GLib.idle_add(self._focus_nudge, info),
            task_titles_fn=self._tasks.today_titles,
        )
        self._proactive = proactive.ProactiveEngine(
            deliver_fn=lambda kind, md: GLib.idle_add(self._proactive_deliver, kind, md),
            task_mgr=self._tasks,
            guardian=self._guardian,
        )
        self._briefing_open = False
        self._nudge_active = False  # a pushed nudge owns the results — don't auto-fill windows
        self._dashboard = None

        # Ambient focus watching: on from login (unless an explicit focus session
        # was restored, which takes precedence, or the user turned watching off).
        if config.watch_enabled() and not self._guardian.is_active():
            self._guardian.start_ambient()

        self._build_ui()
        self._wire_keys()
        self._refresh_model_button()
        self._apply_geometry()
        self._perm_server = PermissionServer(self._agent_permission)
        try:
            self._perm_server.start()
        except Exception:
            pass

    def _apply_geometry(self):
        height = 700
        disp = Gdk.Display.get_default()
        if disp is not None:
            mons = disp.get_monitors()
            if mons.get_n_items() > 0:
                geo = mons.get_item(0).get_geometry()
                height = int(geo.height * 0.62)
        # Grow the window by the halo margin on every side so the card keeps its
        # intended size and the glow has transparent room to bloom into.
        width = WINDOW_WIDTH + 2 * GLOW_MARGIN
        height += 2 * GLOW_MARGIN
        self.set_default_size(width, height)
        self.set_size_request(width, height)

    def _build_ui(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.add_css_class("spotlight-card")
        outer.set_overflow(Gtk.Overflow.HIDDEN)
        outer.set_vexpand(True)
        outer.set_valign(Gtk.Align.FILL)
        self.set_content(outer)
        self._card = outer

        input_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        input_row.add_css_class("input-row")
        input_row.set_size_request(-1, INPUT_HEIGHT)

        icon = Gtk.Label(label="✦")
        icon.add_css_class("prompt-icon")
        input_row.append(icon)

        self.entry = Gtk.Entry()
        self.entry.set_has_frame(False)
        self.entry.set_hexpand(True)
        self.entry.set_placeholder_text(self._saved_placeholder)
        self.entry.add_css_class("prompt-entry")
        self.entry.connect("activate", self._on_submit)
        self.entry.connect("changed", self._on_entry_changed)
        input_row.append(self.entry)

        self.model_btn = Gtk.MenuButton()
        self.model_btn.add_css_class("model-btn")
        self.model_btn.set_tooltip_text("Switch model")
        self.model_btn.set_label("model")
        input_row.append(self.model_btn)

        self.mic_btn = Gtk.Button()
        self.mic_btn.add_css_class("mic-btn")
        self.mic_btn.set_tooltip_text("Voice input — click to start, click again to stop")
        self.mic_btn.set_child(Gtk.Label(label="●"))
        self.mic_btn.connect("clicked", lambda *_: self._toggle_recording())
        input_row.append(self.mic_btn)

        self.term_btn = Gtk.Button()
        self.term_btn.add_css_class("mic-btn")
        self.term_btn.set_tooltip_text("Terminal ($ to toggle)")
        self.term_btn.set_child(Gtk.Label(label=">_"))
        self.term_btn.connect("clicked", lambda *_: self._toggle_terminal())
        input_row.append(self.term_btn)

        self.stop_btn = Gtk.Button(label="◼ Stop")
        self.stop_btn.add_css_class("stop-btn")
        self.stop_btn.set_tooltip_text("Stop the agent")
        self.stop_btn.connect("clicked", lambda *_: self._stop_agent())
        self.stop_btn.set_visible(False)
        input_row.append(self.stop_btn)

        self.new_btn = Gtk.Button(label="New")
        self.new_btn.add_css_class("ghost-btn")
        self.new_btn.set_tooltip_text("Clear conversation (Ctrl+N)")
        self.new_btn.connect("clicked", lambda *_: self._new_chat())
        self.new_btn.set_visible(False)
        input_row.append(self.new_btn)

        outer.append(input_row)

        self.results_revealer = Gtk.Revealer()
        self.results_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.results_revealer.set_transition_duration(160)
        outer.append(self.results_revealer)

        results_scroll = Gtk.ScrolledWindow()
        results_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        results_scroll.set_max_content_height(360)
        results_scroll.set_propagate_natural_height(True)
        results_scroll.add_css_class("results-scroll")
        self.results_list = Gtk.ListBox()
        self.results_list.add_css_class("results-list")
        self.results_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.results_list.connect("row-activated", self._on_row_activated)
        results_scroll.set_child(self.results_list)
        self.results_revealer.set_child(results_scroll)
        self._results: list = []
        self._windows: list = []

        self.term_revealer = Gtk.Revealer()
        self.term_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.term_revealer.set_transition_duration(160)
        self.term_revealer.add_css_class("term-area")
        outer.append(self.term_revealer)
        self._terminal = None

        self.response_revealer = Gtk.Revealer()
        self.response_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_DOWN)
        self.response_revealer.set_transition_duration(220)
        outer.append(self.response_revealer)

        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_min_content_height(RESPONSE_MIN_HEIGHT)
        self.scroll.set_max_content_height(RESPONSE_MAX_HEIGHT)
        self.scroll.set_propagate_natural_height(True)
        self.scroll.add_css_class("response-scroll")
        self.response_revealer.set_child(self.scroll)

        self.web = WebKit.WebView()
        self.web.set_vexpand(True)
        self.web.set_hexpand(True)
        self.web.set_background_color(Gdk.RGBA())
        settings = self.web.get_settings()
        settings.set_enable_developer_extras(False)
        settings.set_enable_smooth_scrolling(True)
        settings.set_enable_javascript(True)

        ucm = self.web.get_user_content_manager()
        ucm.register_script_message_handler("copy", None)
        ucm.connect("script-message-received::copy", self._on_copy_message)
        ucm.register_script_message_handler("tts", None)
        ucm.connect("script-message-received::tts", self._on_tts_message)

        self.web.connect("load-changed", self._on_load_changed)
        self.web.load_html(PAGE_HTML, "file:///")
        self.scroll.set_child(self.web)

    def _wire_keys(self):
        ctrl = Gtk.EventControllerKey()
        # Capture phase so our shortcuts (esp. Ctrl+C to copy a file) are seen
        # before the focused entry's built-in bindings. We return False for
        # anything we don't claim, so normal typing still reaches the entry.
        ctrl.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        ctrl.connect("key-pressed", self._on_key)
        self.add_controller(ctrl)
        self.connect("notify::is-active", self._on_active_changed)

    def _on_key(self, _ctrl, keyval, _keycode, state):
        if keyval == Gdk.KEY_Escape:
            self.hide_overlay()
            return True
        if keyval == Gdk.KEY_n and (state & Gdk.ModifierType.CONTROL_MASK):
            self._new_chat()
            return True
        if keyval == Gdk.KEY_c and (state & Gdk.ModifierType.CONTROL_MASK):
            # Copy the selected file itself to the clipboard — unless the user
            # has selected text in the search box (then let Entry copy that).
            has_text_selection = self.entry.get_selection_bounds()[0]
            if not has_text_selection:
                row = self.results_list.get_selected_row()
                res = getattr(row, "_result", None) if row else None
                if res and res.kind == "file" and res.path:
                    self._copy_file_result(res)
                    return True
            return False
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace) and not self.entry.get_text():
            # Empty entry + Delete on a selected task removes it.
            row = self.results_list.get_selected_row()
            res = getattr(row, "_result", None) if row else None
            if res and res.kind in ("task-item", "habit-item") and res.path:
                try:
                    self._tasks.delete(int(res.path))
                except (TypeError, ValueError):
                    pass
                self._show_tasks()
                return True
        if keyval in (Gdk.KEY_Down, Gdk.KEY_Up) and self.results_revealer.get_reveal_child():
            self._move_selection(1 if keyval == Gdk.KEY_Down else -1)
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and (state & Gdk.ModifierType.CONTROL_MASK):
            row = self.results_list.get_selected_row()
            res = getattr(row, "_result", None) if row else None
            if res and res.kind == "file" and res.path:
                launcher.reveal_in_folder(res.path)
                self.hide_overlay()
                return True
        return False

    def _move_selection(self, delta: int):
        rows = []
        i = 0
        while True:
            r = self.results_list.get_row_at_index(i)
            if r is None:
                break
            rows.append(r)
            i += 1
        if not rows:
            return
        cur = self.results_list.get_selected_row()
        idx = rows.index(cur) if cur in rows else 0
        idx = max(0, min(len(rows) - 1, idx + delta))
        self.results_list.select_row(rows[idx])
        rows[idx].grab_focus()
        self.entry.grab_focus_without_selecting()

    def _on_load_changed(self, _web, event):
        if event == WebKit.LoadEvent.FINISHED:
            self._page_ready = True

    def _on_copy_message(self, _mgr, message):
        text = message.to_string()
        clipboard = Gdk.Display.get_default().get_clipboard()
        clipboard.set(text)

    def _copy_file_result(self, res):
        """Put the actual file on the clipboard so it can be pasted/sent
        elsewhere, then confirm inline. The overlay stays open; switching to
        the target app auto-hides it (focus-out), then you paste."""
        ok = self._copy_file_to_clipboard(res.path)
        res.subtitle = (
            "✓ Copied — switch to your app and paste to send"
            if ok else "Couldn't copy this file"
        )
        self._populate_results()
        self._select_result(res)

    def _file_content_provider(self, path: str):
        """Build a clipboard/drag content provider exposing a file in every
        format other apps expect: uri-list (attach), gnome-copied-files (paste
        in Files), image pixels for images, and a plain-text path fallback."""
        gfile = Gio.File.new_for_path(path)
        uri = gfile.get_uri()
        providers = []

        # 1) File reference → standard text/uri-list. File managers, mail
        #    clients, and many chat apps accept this to attach/receive the file.
        try:
            flist = Gdk.FileList.new_from_array([gfile])
            val = GObject.Value(Gdk.FileList)
            val.set_boxed(flist)
            providers.append(Gdk.ContentProvider.new_for_value(val))
        except Exception:
            pass

        # 2) GNOME/Nautilus "copied files" format — makes Paste in Files
        #    actually copy the file in.
        gnome_bytes = GLib.Bytes.new(f"copy\n{uri}".encode("utf-8"))
        providers.append(
            Gdk.ContentProvider.new_for_bytes("x-special/gnome-copied-files", gnome_bytes)
        )

        # 3) For images, also offer the pixels so it lands in chats/docs that
        #    expect image data rather than a file reference.
        ctype, _ = Gio.content_type_guess(path, None)
        if ctype and ctype.startswith("image/"):
            try:
                ok, data = GLib.file_get_contents(path)
                if ok and len(data) <= 25 * 1024 * 1024:
                    providers.append(
                        Gdk.ContentProvider.new_for_bytes(ctype, GLib.Bytes.new(data))
                    )
            except Exception:
                pass

        # 4) Plain-text fallback: the file path (useful in terminals/editors).
        sval = GObject.Value(str)
        sval.set_string(path)
        providers.append(Gdk.ContentProvider.new_for_value(sval))

        return Gdk.ContentProvider.new_union(providers)

    def _copy_file_to_clipboard(self, path: str) -> bool:
        try:
            union = self._file_content_provider(path)
            Gdk.Display.get_default().get_clipboard().set_content(union)
            return True
        except Exception:
            return False

    def _select_result(self, res):
        i = 0
        while True:
            r = self.results_list.get_row_at_index(i)
            if r is None:
                break
            if getattr(r, "_result", None) is res:
                self.results_list.select_row(r)
                return
            i += 1

    def _attach_file_drag(self, box, res):
        """Make a file result row draggable: drag it out of Spotlight straight
        into another window (chat, mail, Files) to send/attach it."""
        src = Gtk.DragSource()
        src.set_actions(Gdk.DragAction.COPY)
        src.connect("prepare", self._on_drag_prepare, res.path)
        src.connect("drag-begin", self._on_drag_begin, box, res)
        src.connect("drag-end", self._on_drag_end, box)
        box.add_controller(src)
        try:
            box.set_cursor(Gdk.Cursor.new_from_name("grab", None))
        except Exception:
            pass

    def _on_drag_prepare(self, _src, _x, _y, path):
        try:
            return self._file_content_provider(path)
        except Exception:
            return None

    def _on_drag_begin(self, src, drag, box, res):
        # Big file icon lifts off under the cursor.
        try:
            gicon = res.gicon or Gio.ThemedIcon.new(res.icon_name or "text-x-generic")
            theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
            paintable = theme.lookup_by_gicon(
                gicon, 64, 1, Gtk.TextDirection.NONE, Gtk.IconLookupFlags.PRELOAD
            )
            src.set_icon(paintable, 32, 32)
        except Exception:
            pass
        # Springy pop on the row, then dim it for the duration of the drag.
        box.add_css_class("drag-pop")
        box.add_css_class("dragging")
        GLib.timeout_add(240, lambda: (box.remove_css_class("drag-pop"), False)[1])

    def _on_drag_end(self, _src, _drag, _delete, box):
        box.remove_css_class("drag-pop")
        box.remove_css_class("dragging")
        return False

    def _on_tts_message(self, _mgr, message):
        try:
            payload = json.loads(message.to_string())
        except Exception:
            return
        action = payload.get("action")
        if action == "stop":
            tts.stop()
            return
        if action == "speak":
            text = payload.get("text", "")
            tts.speak_async(
                text,
                on_status=lambda m: GLib.idle_add(self._eval, f"ttsStatus({json.dumps(m)});"),
                on_done=lambda err: GLib.idle_add(self._eval, "ttsFinished();"),
            )

    def show_overlay(self):
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.present()
        if self._terminal is not None and self.term_revealer.get_reveal_child():
            self._terminal.grab_focus()
        else:
            self.entry.grab_focus()
        self._prefetch_windows()
        # Calm ready-glow on open — unless an answer is already on screen (then
        # stay dark so it doesn't compete with reading).
        if self.response_revealer.get_reveal_child():
            self._stop_glow()
        else:
            self._start_glow()

    # ---- intelligence rim ---------------------------------------------------
    # The rim breathes only when it should: a calm "ready" glow when the overlay
    # is idle and empty, a warmer pulse while the AI is thinking. It fades out of
    # the way while you type and once an answer is on screen, so you can focus.
    def _glow_interval(self) -> int:
        return GLOW_BUSY_MS if self._glow_busy else GLOW_IDLE_MS

    def _start_glow(self):
        """Overlay opened — begin from the calm ready glow."""
        if self._card is None:
            return
        self._card.remove_css_class("busy")
        self._glow_busy = False
        self._glow_active = False
        self._glow_wake()

    def _glow_wake(self):
        """Fade the rim in and breathe (no-op if already glowing)."""
        if self._card is None or self._glow_active:
            return
        self._glow_active = True
        self._glow_on = False
        self._card.add_css_class("aura")
        self._schedule_glow()

    def _glow_sleep(self):
        """Smoothly fade the rim out and pause breathing (no-op if already off)."""
        if self._card is None or not self._glow_active:
            return
        self._glow_active = False
        if self._glow_timer_id is not None:
            GLib.source_remove(self._glow_timer_id)
            self._glow_timer_id = None
        self._card.remove_css_class("peak")
        self._card.remove_css_class("aura")  # transition fades it out
        self._glow_on = False

    def _schedule_glow(self):
        if self._glow_timer_id is not None:
            GLib.source_remove(self._glow_timer_id)
        self._glow_timer_id = GLib.timeout_add(self._glow_interval(), self._glow_tick)

    def _glow_tick(self):
        if self._card is None or not self.get_visible() or not self._glow_active:
            self._glow_timer_id = None
            return False
        self._glow_on = not self._glow_on
        (self._card.add_css_class if self._glow_on
         else self._card.remove_css_class)("peak")
        self._glow_timer_id = GLib.timeout_add(self._glow_interval(), self._glow_tick)
        return False  # rescheduled with the current cadence above

    def _stop_glow(self):
        """Overlay hidden — tear it all down."""
        if self._glow_timer_id is not None:
            GLib.source_remove(self._glow_timer_id)
            self._glow_timer_id = None
        if self._card is not None:
            for cls in ("aura", "peak", "busy"):
                self._card.remove_css_class(cls)
        self._glow_active = False
        self._glow_busy = False
        self._glow_on = False

    def _set_glow_busy(self, busy: bool):
        """Warm + quicken the rim while the AI is thinking."""
        if self._card is None or self._glow_busy == busy:
            return
        self._glow_busy = busy
        if busy:
            self._card.add_css_class("busy")
        else:
            self._card.remove_css_class("busy")
        if self._glow_active and self.get_visible():
            self._schedule_glow()

    def _prefetch_windows(self):
        """Fetch the open-window list off-thread so an empty box can show an
        instant MRU 'Alt-Tab' list and typing filters with zero latency."""
        def run():
            wl = windows.list_windows()
            GLib.idle_add(self._on_windows_loaded, wl)

        threading.Thread(target=run, daemon=True).start()

    def _on_windows_loaded(self, wl):
        self._windows = wl
        if (self.get_visible() and not self._streaming
                and not self._nudge_active
                and not self.entry.get_text().strip()
                and not self.response_revealer.get_reveal_child()):
            self._results = launcher.window_results(self._windows, "")
            self._populate_results()
        return False

    def hide_overlay(self):
        self.results_revealer.set_reveal_child(False)
        self._nudge_active = False
        self._stop_glow()
        self.set_visible(False)

    def _on_active_changed(self, *_):
        if self.is_active() or not self.get_visible():
            return
        pop = self.model_btn.get_popover()
        if pop is not None and pop.get_visible():
            return
        self.hide_overlay()

    def _eval(self, js: str):
        self.web.evaluate_javascript(js, -1, None, None, None, None, None)

    def _refresh_model_button(self):
        current = self._router.model_id
        display = current.split(":", 1)[1] if ":" in current else current
        self.model_btn.set_label(display)
        self.model_btn.set_menu_model(self._build_model_menu())
        self._refresh_mic_tooltip()

    def _refresh_mic_tooltip(self):
        v = current_voice_model()
        v_short = v.split(":", 1)[1] if ":" in v else v
        self.mic_btn.set_tooltip_text(f"Voice input ({v_short}) — click to start/stop")

    def _build_model_menu(self) -> Gio.Menu:
        root = Gio.Menu()
        app = self.get_application()
        if app:
            if not app.lookup_action("set-model"):
                action = Gio.SimpleAction.new("set-model", GLib.VariantType.new("s"))
                action.connect("activate", self._on_set_model_action)
                app.add_action(action)
            if not app.lookup_action("set-voice-model"):
                vaction = Gio.SimpleAction.new("set-voice-model", GLib.VariantType.new("s"))
                vaction.connect("activate", self._on_set_voice_model_action)
                app.add_action(vaction)
            if not app.lookup_action("set-tts-voice"):
                taction = Gio.SimpleAction.new("set-tts-voice", GLib.VariantType.new("s"))
                taction.connect("activate", self._on_set_tts_voice_action)
                app.add_action(taction)
            if not app.lookup_action("noop"):
                noop = Gio.SimpleAction.new("noop", None)
                noop.set_enabled(False)
                app.add_action(noop)

        chat_models = list_available_models()
        if not chat_models:
            root.append("No chat models — install Ollama models or set groq_api_key", "app.noop")
        else:
            groups: dict[str, list[tuple[str, str]]] = {}
            for mid, label, group in chat_models:
                groups.setdefault(group, []).append((mid, label))
            for group, items in groups.items():
                section = Gio.Menu()
                for mid, label in items:
                    section.append(label, f"app.set-model('{mid}')")
                root.append_section(f"Chat — {group}", section)

        voice_groups: dict[str, list[tuple[str, str]]] = {}
        for mid, label, group in list_voice_models():
            voice_groups.setdefault(group, []).append((mid, label))
        for group, items in voice_groups.items():
            section = Gio.Menu()
            for mid, label in items:
                section.append(label, f"app.set-voice-model('{mid}')")
            root.append_section(group, section)

        tts_groups: dict[str, list[tuple[str, str]]] = {}
        for mid, label, group in tts.list_tts_voices():
            tts_groups.setdefault(group, []).append((mid, label))
        for group, items in tts_groups.items():
            section = Gio.Menu()
            for mid, label in items:
                section.append(label, f"app.set-tts-voice('{mid}')")
            root.append_section(group, section)
        return root

    def _on_set_model_action(self, _action, param):
        mid = param.get_string()
        self._router.set_model(mid)
        self._refresh_model_button()

    def _on_set_voice_model_action(self, _action, param):
        mid = param.get_string()
        save_voice_model(mid)
        self._refresh_mic_tooltip()

    def _on_set_tts_voice_action(self, _action, param):
        tts.save_tts_voice(param.get_string())

    def _on_entry_changed(self, _entry):
        if self._streaming:
            return
        self._query_gen += 1
        gen = self._query_gen
        text = self.entry.get_text()
        stripped = text.strip()

        # Typing dismisses an active nudge — the user is taking over to search.
        if stripped:
            self._nudge_active = False

        # Rim: fade out while typing or while an answer is on screen; calm
        # ready-glow only when the box is empty and nothing's been answered.
        if stripped or self.response_revealer.get_reveal_child():
            self._glow_sleep()
        else:
            self._glow_wake()

        if not stripped:
            if self._nudge_active:
                return  # keep the nudge's action list on screen
            self._results = launcher.window_results(self._windows, "")
            self._populate_results()
            return

        if stripped == ";" or stripped.startswith(";"):
            self._show_clipboard(stripped[1:].strip())
            return
        if stripped.lower() in ("clip", "clips", "clipboard", "paste", "history"):
            self._show_clipboard("")
            return

        low = stripped.lower()
        if low == "focus" or low.startswith("focus "):
            self._show_focus(stripped[5:].strip())
            return
        if low in ("watch", "watch on", "watch off", "watch status"):
            self._show_watch(low[5:].strip() if len(low) > 5 else "")
            return

        if stripped.startswith("+") and len(stripped) > 1:
            self._show_task_add(stripped[1:].strip())
            return
        if low in ("todo", "todos", "tasks", "task", "t", "day", "agenda"):
            self._show_tasks()
            return
        if low in ("dashboard", "board", "manage", "app", "report", "reports"):
            self._open_dashboard("report" if low.startswith("report") else "tasks")
            return
        if low in ("memory", "about me", "about-me", "aboutme", "profile"):
            self._open_dashboard("memory")
            return
        if low in ("brief", "briefing", "morning", "good morning"):
            self._run_briefing("morning")
            return
        if low in ("review", "evening", "recap", "wrap up", "wrap-up"):
            self._run_briefing("evening")
            return
        if low.startswith("remember ") or low.startswith("remember:"):
            fact = stripped.split(maxsplit=1)[1] if " " in stripped else ""
            fact = fact.lstrip(": ").strip()
            self._show_remember(fact)
            return
        if low in ("agenda", "schedule", "calendar", "cal"):
            self._show_agenda("calendar")
            return
        if low in ("mail summary", "summarize mail", "summarize inbox",
                   "inbox summary", "mail digest", "inbox digest",
                   "important mail", "important email", "priority mail",
                   "what to read"):
            self._run_mail_summary()
            return
        if low in ("mail", "inbox", "email", "gmail"):
            self._show_agenda("mail")
            return
        if low == "google" or low.startswith("google "):
            self._google_cmd(stripped[6:].strip().lower())
            return

        if stripped == "$" or stripped.startswith("$ "):
            cmd = stripped[1:].strip()
            self._results = [launcher.Result(
                kind="terminal",
                title="Open terminal" + (f" and run: {cmd}" if cmd else ""),
                subtitle="Interactive shell inside Spotlight",
                icon_name="utilities-terminal",
                score=1000,
            )]
            self._populate_results()
            return

        if stripped.startswith(">") and len(stripped) > 1:
            task = stripped[1:].strip()
            self._results = [launcher.Result(
                kind="agent",
                title=f"Run agent: {task or '…'}",
                subtitle="Claude Code with system access (no deletes without asking)",
                icon_name="utilities-terminal",
                score=1000,
            )]
            self._populate_results()
            return

        page_q = self._page_query(stripped)
        if page_q is not None:
            label = page_q or "…"
            self._results = [launcher.Result(
                kind="page",
                title=f"Ask about current page: {label}",
                subtitle="Reads the text of your active browser tab",
                icon_name="text-html",
                score=1000,
            )]
            self._populate_results()
            return

        if stripped.startswith("/") and len(stripped) > 1:
            self._results = []
            self._populate_results()
            launcher.search_files_async(
                stripped[1:], gen,
                lambda g, files: GLib.idle_add(self._merge_file_results, g, files, True),
            )
            return

        self._results = launcher.get_results(text)
        if self._windows:
            self._results.extend(launcher.window_results(self._windows, stripped))
            self._results.sort(key=lambda r: r.score, reverse=True)
        self._populate_results()
        if len(stripped) >= 3 and launcher.file_search_available():
            launcher.search_files_async(
                stripped, gen,
                lambda g, files: GLib.idle_add(self._merge_results, g, files, {"file"}),
            )
        if len(stripped) >= 2 and browser.tabs_available():
            browser.search_tabs_async(
                stripped, gen,
                lambda g, tabs: GLib.idle_add(self._merge_results, g, tabs, {"tab"}),
            )

    def _show_clipboard(self, query: str):
        results = clipboard.clipboard_results(self._clipboard_mgr, query)
        if not results:
            msg = "No matches" if query else "Clipboard history is empty — copy something"
            results = [launcher.Result(
                kind="clip-empty",
                title=msg,
                subtitle="Type ; then a word to filter · Enter on an item copies it back",
                icon_name="edit-paste",
                score=0,
            )]
        self._results = results
        self._populate_results()

    def _show_focus(self, rest: str):
        R = launcher.Result
        low = rest.lower()
        results: list = []
        if low in ("stop", "off", "end", "done"):
            results = [R(kind="focus-stop", title="End focus session",
                        subtitle="Stop tracking and judging activity",
                        icon_name="media-playback-stop", score=1000)]
        elif low in ("report", "today", "summary", "insight", "insights"):
            results = [
                R(kind="focus-report", title="Focus report — today",
                  subtitle="AI summary of where your time went", icon_name="x-office-calendar",
                  score=1000, path="8"),
                R(kind="focus-report", title="Focus report — last hour",
                  subtitle="What you've been doing recently", icon_name="x-office-calendar",
                  score=999, path="1"),
            ]
        elif rest:
            results = [R(kind="focus-start", title=f"Start focus: {rest}",
                        subtitle="Spotlight will nudge you if you drift off this",
                        icon_name="object-select", score=1000, path=rest)]
        else:
            st = self._guardian.status()
            if st.get("active"):
                snz = " · snoozed" if st.get("snoozed") else ""
                results.append(R(kind="focus-info", title=f"🎯 Focusing: {st['goal']}",
                                 subtitle=f"{st['minutes']} min in{snz}",
                                 icon_name="object-select", score=1000))
                results.append(R(kind="focus-report", title="Focus report",
                                 subtitle="See where your time went", icon_name="x-office-calendar",
                                 score=900, path="8"))
                results.append(R(kind="focus-stop", title="End focus session",
                                 subtitle="Stop tracking", icon_name="media-playback-stop",
                                 score=800))
            else:
                results.append(R(kind="focus-info", title="No active focus session",
                                 subtitle="Type  focus <what you're working on>  to start",
                                 icon_name="object-select", score=1000))
                results.append(R(kind="focus-report", title="Focus report — today",
                                 subtitle="Review logged activity", icon_name="x-office-calendar",
                                 score=900, path="8"))
        self._results = results
        self._populate_results()

    def _start_focus(self, goal: str):
        self._guardian.start_focus(goal)
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        md = (
            f"🎯 **Focus on:** {goal}\n\n"
            "I'll keep an eye on your activity and pop up if you start drifting onto "
            "unrelated things. Type `focus stop` to end, or `focus report` anytime to "
            "see where your time went."
        )
        self._eval(f"startAssistant(); updateAssistant({json.dumps(render_markdown(md))}); finishAssistant();")

    def _stop_focus(self):
        self._guardian.stop_focus()
        # Fall back to ambient watching if it's enabled.
        if config.watch_enabled():
            self._guardian.start_ambient()
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        tail = ("Ambient watching is still on." if config.watch_enabled()
                else "Activity tracking paused.")
        self._eval(f"startAssistant(); updateAssistant({json.dumps(render_markdown('✅ Focus session ended. ' + tail))}); finishAssistant();")

    def _set_watch(self, on: bool):
        """Turn the always-on ambient guardian on/off and persist the choice."""
        config.save_state({"watch_enabled": on})
        if on:
            if not self._guardian.is_active():
                self._guardian.start_ambient()
        else:
            self._guardian.stop_ambient()

    def _show_watch(self, arg: str):
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        if arg == "on":
            self._set_watch(True)
            md = ("👁️ **Watching, gently.** I'll keep an eye on your activity and "
                  "check in if you drift from today's tasks. Type `watch off` to stop.")
        elif arg == "off":
            self._set_watch(False)
            md = "🛑 **Watching paused.** I won't track or nudge until you `watch on` again."
        else:
            on = config.watch_enabled()
            md = (f"👁️ Ambient watching is **{'on' if on else 'off'}**. "
                  f"Use `watch {'off' if on else 'on'}` to change it.")
        self._eval(f"startAssistant(); updateAssistant({json.dumps(render_markdown(md))}); finishAssistant();")

    def _focus_report(self, hours: float):
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        self._eval("startAssistant(); updateAssistant('<p><em>Analyzing your activity…</em></p>');")
        self._guardian.report_async(
            hours, lambda md: GLib.idle_add(self._render_report, md)
        )

    def _render_report(self, md: str):
        self._eval(f"updateAssistant({json.dumps(render_markdown(md))}); finishAssistant();")
        return False

    def _focus_nudge(self, info: dict):
        """Pop the overlay and gently confront the drift with quick actions."""
        activity = info.get("activity") or "something unrelated"
        minutes = info.get("minutes", 1)
        reason = info.get("reason") or ""
        ambient = info.get("ambient")
        name = (config.user_identity().get("name") or "").split()[:1]
        who = name[0] if name else ""

        if ambient:
            tasks = info.get("tasks") or []
            if tasks:
                tail = "; ".join(tasks[:2])
                pending = f"You've still got {tail}. Want to get back to it?"
            else:
                pending = "Is this really how you want to spend the next hour?"
            head = f"{who}, is {activity} truly what you want right now?" if who else \
                   f"Is {activity} truly what you want right now?"
            msg = f"~{minutes} min on {activity}. {pending}"
            stop_label = "⏹ Stop watching me today"
            stop_sub = "Turn the focus guardian off"
            stop_kind = "watch-off"
        else:
            goal = info.get("goal") or "your task"
            head = f"🎯 Focus check: {activity}"
            msg = f"You've been on {activity} for ~{minutes} min — unrelated to “{goal}”."
            stop_label = "⏹ End focus session"
            stop_sub = reason or "Stop tracking"
            stop_kind = "focus-stop"

        R = launcher.Result
        self._results = [
            R(kind="focus-info", title=head, subtitle=msg,
              icon_name="dialog-warning", score=1000),
            R(kind="focus-back", title="✓ Back on task", subtitle="Dismiss and keep watching",
              icon_name="object-select", score=900),
            R(kind="focus-snooze", title="⏰ Snooze 10 min", subtitle="Give me a break — stop nudging",
              icon_name="alarm", score=800, path="600"),
            R(kind=stop_kind, title=stop_label, subtitle=stop_sub,
              icon_name="media-playback-stop", score=700),
        ]
        self._nudge_active = True
        self.response_revealer.set_reveal_child(False)
        self.show_overlay()
        self._populate_results()
        return False

    # ---- Tasks & Day --------------------------------------------------------
    @staticmethod
    def _fmt_due(due) -> str:
        if not due:
            return ""
        import time as _t
        from datetime import datetime as _dt
        now = _t.time()
        d = _dt.fromtimestamp(due)
        if due < now:
            mins = int((now - due) / 60)
            if mins < 60:
                return f"overdue {mins}m"
            if mins < 1440:
                return f"overdue {mins // 60}h"
            return f"overdue {mins // 1440}d"
        same_day = _dt.fromtimestamp(now).date() == d.date()
        if same_day:
            return "due " + d.strftime("%-I:%M %p").lower()
        return "due " + d.strftime("%a %-I:%M%p").lower()

    def _show_task_add(self, text: str):
        R = launcher.Result
        if not text:
            self._results = [R(kind="task-info", title="Add a task",
                               subtitle="e.g.  + submit essay !fri 5pm   ·   + read 10 pages @daily   ·   * = priority",
                               icon_name="list-add", score=1000)]
            self._populate_results()
            return
        hint = "Press Enter to add"
        if "!" in text:
            ts = tasks.parse_due(text.split("!", 1)[1])
            if ts:
                hint = "Deadline: " + self._fmt_due(ts).replace("due ", "")
        if "@" in text:
            hint += " · recurring habit"
        self._results = [R(kind="task-add", title=f"➕ Add: {text}", subtitle=hint,
                           icon_name="list-add", score=1000, path=text)]
        self._populate_results()

    def _show_tasks(self):
        R = launcher.Result
        v = self._tasks.today_view()
        results: list = []

        def add_section(items, label, base_score, warn=False):
            for it in items:
                due_txt = self._fmt_due(it.get("due"))
                sub = " · ".join(x for x in (label, due_txt) if x)
                star = "★ " if it.get("priority") else ""
                results.append(R(
                    kind="task-item", title=f"{star}{it['title']}", subtitle=sub or "Enter to complete",
                    icon_name="dialog-warning" if warn else "checkbox-symbolic",
                    score=base_score, path=str(it["id"]),
                ))

        add_section(v["overdue"], "OVERDUE", 1000, warn=True)
        add_section(v["due_today"], "Due today", 950)
        add_section(v["pinned"], "Today", 900)
        for h in v["habits"]:
            mark = "✓" if h["done"] else "○"
            results.append(R(
                kind="habit-item" if not h["done"] else "task-info",
                title=f"{mark} {h['title']}", subtitle="Habit · done today" if h["done"] else "Habit · Enter to check off",
                icon_name="emblem-default" if h["done"] else "appointment-soon",
                score=850 if not h["done"] else 600, path=str(h["id"]),
            ))
        add_section(v["upcoming"], "Upcoming", 500)

        results.append(R(kind="open-dashboard", title="🗔 Open full board",
                         subtitle="Manage everything & view reports in the dashboard",
                         icon_name="view-grid-symbolic", score=200))
        if len(results) == 1:  # only the dashboard row → list is empty
            results.insert(0, R(kind="task-info", title="Nothing on your list yet",
                                subtitle="Add one:  + submit essay !fri 5pm   (★ with *, habit with @daily)",
                                icon_name="checkbox-checked-symbolic", score=1000))
        self._results = results
        self._populate_results()

    def _add_task(self, text: str):
        res = self._tasks.add(text)
        self.entry.set_text("")
        if res:
            self._show_tasks()  # show it land in the list
        return res

    def _show_remember(self, fact: str):
        R = launcher.Result
        if not fact:
            self._results = [R(kind="memory-info", title="Remember something about you",
                               subtitle="e.g.  remember I'm studying Computer Engineering at KNUST",
                               icon_name="emblem-favorite", score=1000)]
        else:
            self._results = [R(kind="memory-add", title=f"🧠 Remember: {fact}",
                               subtitle="Saved to your memory · used to personalize future help",
                               icon_name="emblem-favorite", score=1000, path=fact)]
        self._populate_results()

    def _show_agenda(self, mode: str):
        from . import google_ctx
        R = launcher.Result
        if not google_ctx.configured():
            self._results = [R(kind="google-info", title="Connect your Google account",
                               subtitle="One-time setup — type  google connect  to begin",
                               icon_name="x-office-calendar", score=1000)]
            self._populate_results()
            return
        if not google_ctx.authorized():
            self._results = [R(kind="google-connect", title="Connect Google account",
                               subtitle="Authorize read-only Calendar & Gmail", icon_name="x-office-calendar",
                               score=1000)]
            self._populate_results()
            return
        self._results = [R(kind="google-info", title="Loading…",
                           subtitle="Fetching from Google", icon_name="content-loading-symbolic", score=1000)]
        self._populate_results()
        gen = self._query_gen

        def run():
            events = google_ctx.upcoming_events(hours=72) if mode != "mail" else []
            gtasks = google_ctx.pending_tasks() if mode != "mail" else []
            mail = google_ctx.unread_mail() if mode != "calendar" else []
            GLib.idle_add(self._agenda_loaded, gen, events, gtasks, mail)

        threading.Thread(target=run, daemon=True).start()

    def _agenda_loaded(self, gen, events, gtasks, mail):
        from . import google_ctx
        if gen != self._query_gen or not self.get_visible():
            return False
        R = launcher.Result
        results = []
        for e in events:
            when = google_ctx.fmt_event_time(e["start"], e["all_day"])
            loc = f" · {e['location']}" if e["location"] else ""
            results.append(R(kind="agenda-event", title=f"📅 {e['summary']}",
                             subtitle=f"{when}{loc}", icon_name="x-office-calendar", score=900,
                             path="https://calendar.google.com/"))
        for t in gtasks:
            due = google_ctx.fmt_task_due(t["due"])
            extra = " · ".join(x for x in (t.get("list", ""), f"due {due}" if due else "") if x)
            results.append(R(kind="agenda-task", title=f"✓ {t['title']}",
                             subtitle=extra or "Google Tasks", icon_name="checkbox-checked-symbolic",
                             score=850, path="https://tasks.google.com/"))
        for m in mail:
            results.append(R(kind="agenda-mail", title=f"✉ {m['subject']}",
                             subtitle=f"{m['from']} — {m['snippet']}", icon_name="mail-unread",
                             score=800, path="https://mail.google.com/mail/u/0/#inbox"))
        if google_ctx.needs_reauth():
            results.append(R(kind="google-reauth", title="Reconnect to enable Google Tasks",
                             subtitle="New read-only permission — reconnect once to grant it",
                             icon_name="view-refresh-symbolic", score=300))
        if not results:
            results = [R(kind="google-info", title="All clear",
                         subtitle="No upcoming events, tasks, or unread mail",
                         icon_name="x-office-calendar", score=1000)]
        self._results = results
        self._populate_results()
        return False

    def _google_cmd(self, action: str):
        from . import google_ctx
        R = launcher.Result
        if action in ("disconnect", "logout", "signout"):
            google_ctx.disconnect()
            self._results = [R(kind="google-info", title="Disconnected from Google",
                               subtitle="Stored tokens removed", icon_name="x-office-calendar", score=1000)]
        elif not google_ctx.configured():
            self._results = [R(kind="google-info", title="Add your OAuth client first",
                               subtitle="Save Google 'Desktop app' JSON to ~/.config/ai-spotlight/google_client.json",
                               icon_name="dialog-password", score=1000)]
        elif google_ctx.authorized() and google_ctx.needs_reauth():
            self._results = [R(kind="google-reauth", title="Reconnect Google (new permission)",
                               subtitle="Google Tasks access was added — reconnect to enable it",
                               icon_name="view-refresh-symbolic", score=1000)]
        elif google_ctx.authorized():
            self._results = [R(kind="google-info", title="Already connected ✓",
                               subtitle="Calendar · Tasks · Gmail  ·  google disconnect to revoke",
                               icon_name="x-office-calendar", score=1000)]
        else:
            self._results = [R(kind="google-connect", title="Connect Google account",
                               subtitle="Opens a browser to approve read-only access",
                               icon_name="x-office-calendar", score=1000)]
        self._populate_results()

    def _google_connect(self):
        from . import google_ctx
        from .render import render_markdown
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        self._eval("startAssistant(); updateAssistant('<p><em>Opening your browser to approve "
                   "read-only access…</em></p>');")

        def run():
            ok, msg = google_ctx.authorize()
            GLib.idle_add(lambda: (self._eval(
                f"updateAssistant({json.dumps(render_markdown(msg))}); finishAssistant();"), False)[1])

        threading.Thread(target=run, daemon=True).start()

    def _open_dashboard(self, tab: str = "tasks"):
        if self._dashboard is None:
            self._dashboard = dashboard.DashboardWindow(
                self._tasks, self._guardian, application=self.get_application())
            self._dashboard.connect("close-request", self._on_dashboard_closed)
        self._dashboard.refresh()
        try:
            self._dashboard._stack.set_visible_child_name(tab)
        except Exception:
            pass
        self.hide_overlay()
        self._dashboard.present()

    def _on_dashboard_closed(self, *_):
        # Drop the reference so it's rebuilt fresh next time (and WebKit frees).
        self._dashboard = None
        return False

    # ---- Proactive briefings ------------------------------------------------
    def _run_briefing(self, kind: str):
        """User asked for a briefing now (`brief` / `review`). Show a loading
        bubble and let the engine compose; delivery reuses this bubble."""
        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        self._briefing_open = True
        self._eval("startAssistant(); updateAssistant('<p><em>Putting together your "
                   "briefing…</em></p>');")
        self._proactive.trigger(kind)

    # ---- Mail summary -------------------------------------------------------
    def _run_mail_summary(self):
        """`mail summary` / `important mail` — fetch recent unread mail (with
        bodies) and have the model produce a triage digest."""
        from . import google_ctx
        from .render import render_markdown

        self.entry.set_text("")
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)

        if not google_ctx.configured() or not google_ctx.authorized():
            msg = ("Connect Google first — type **google connect** in the "
                   "overlay to authorize read-only Gmail.")
            self._eval(f"startAssistant(); updateAssistant({json.dumps(render_markdown(msg))}); "
                       f"finishAssistant();")
            return

        self._briefing_open = True
        self._eval("startAssistant(); updateAssistant('<p><em>Reading your "
                   "inbox…</em></p>');")

        def run():
            try:
                mail = google_ctx.unread_mail_full(max_results=12, body_chars=1500)
            except Exception:
                mail = []
            md = self._compose_mail_summary(mail)
            GLib.idle_add(self._proactive_deliver, "mail", md)

        threading.Thread(target=run, daemon=True).start()

    def _compose_mail_summary(self, mail: list[dict]) -> str:
        from . import llm, memory
        name = (config.user_identity().get("name") or "").strip().split()[0] or ""
        greet = f"**{name}, here's your inbox.**" if name else "**Your inbox right now.**"
        if not mail:
            return f"{greet}\n\nNothing unread that needs your attention — clear runway."

        lines = []
        for i, m in enumerate(mail, 1):
            body = (m.get("body") or m.get("snippet") or "").strip()
            body = " ".join(body.split())[:1200]
            lines.append(
                f"--- EMAIL {i} ---\n"
                f"From: {m['from']}\n"
                f"Subject: {m['subject']}\n"
                f"Date: {m.get('date', '')}\n"
                f"Body: {body}"
            )
        facts = "\n".join(lines)

        sys = (
            "You are the user's email triage assistant. Read the unread messages "
            "and produce a concise, scannable digest in Markdown. Be honest about "
            "what actually needs work vs. what's noise. Address the user by their "
            "first name once if provided. Format EXACTLY as:\n"
            "1) One short sentence summarizing the inbox overall.\n"
            "2) **Needs your attention** — a bulleted list of items that require "
            "the user to do something. Each bullet: `**Sender — Subject**` then "
            "a sub-line `— what they want · suggested action`. Skip this section "
            "if nothing actually needs action.\n"
            "3) **FYI** — a short bulleted list of the rest (informational, "
            "newsletters, receipts). One line each, just sender + topic.\n"
            "Never invent senders or details not in the data. Keep it tight — "
            "the user wants to read this in under 30 seconds."
        )
        prompt = (f"The user's name is {name or 'the user'}.\n\n"
                  f"UNREAD MAIL ({len(mail)} messages):\n\n{facts}")
        try:
            if memory.MemoryStore.allow_cloud():
                out = llm.oneshot(prompt, system=sys, fast=False, timeout=45)
            else:
                out = llm.oneshot_local(prompt, system=sys, timeout=60)
        except Exception:
            out = ""
        out = (out or "").strip()
        if len(out) >= 12:
            return out

        # Deterministic fallback — at least show the list.
        parts = [greet, "", "**Unread:**"]
        for m in mail:
            parts.append(f"- **{m['from']} — {m['subject']}**  \n  {m.get('snippet', '')}")
        return "\n".join(parts)

    def _proactive_deliver(self, kind: str, md: str):
        from .render import render_markdown
        html = render_markdown(md)
        if self._briefing_open:
            # Reuse the loading bubble opened by _run_briefing.
            self._briefing_open = False
            self._eval(f"updateAssistant({json.dumps(html)}); finishAssistant();")
        else:
            # Scheduled briefing — surface the overlay with a fresh bubble.
            self.results_revealer.set_reveal_child(False)
            self.response_revealer.set_reveal_child(True)
            self.new_btn.set_visible(True)
            self.present()
            self.entry.set_text("")
            self.entry.grab_focus()
            self._start_glow()
            self._eval(f"startAssistant(); updateAssistant({json.dumps(html)}); finishAssistant();")
        return False

    def _task_nudge(self, payload: dict):
        R = launcher.Result
        kind = payload.get("kind")
        items = payload.get("items", [])
        if not items:
            return False
        if kind == "overdue":
            head = f"⚠ {len(items)} task{'s' if len(items) > 1 else ''} OVERDUE"
            head_sub = "Do one now — pick it and press Enter, or snooze."
        elif kind == "due_soon":
            head = f"⏰ {len(items)} task{'s' if len(items) > 1 else ''} due within the hour"
            head_sub = "Knock it out before the deadline."
        else:
            head = "🔁 Habits still pending today"
            head_sub = "Close them out before the day ends."
        results = [R(kind="task-info", title=head, subtitle=head_sub,
                     icon_name="dialog-warning", score=1000)]
        for it in items:
            due_txt = self._fmt_due(it.get("due")) if it.get("due") else "habit"
            results.append(R(kind="task-item", title=it["title"], subtitle=f"Enter to complete · {due_txt}",
                             icon_name="checkbox-symbolic", score=950, path=str(it["id"])))
        if kind != "habits":
            ids = ",".join(str(it["id"]) for it in items)
            results.append(R(kind="task-snooze", title="⏰ Snooze 1 hour", subtitle="Remind me later",
                             icon_name="alarm", score=500, path=f"{ids}:3600"))
            results.append(R(kind="task-snooze", title="⏰ Push to tomorrow morning", subtitle="9:00 AM tomorrow",
                             icon_name="alarm", score=400, path=f"{ids}:tomorrow"))
        results.append(R(kind="task-info", title="Dismiss", subtitle="I'll deal with it",
                         icon_name="window-close", score=300))
        self._results = results
        # A nudge is a deliberate takeover — clear any stale answer panel so the
        # action list is never suppressed by the response-revealer gate.
        self._nudge_active = True
        self.response_revealer.set_reveal_child(False)
        self.show_overlay()
        self._populate_results()
        return False

    def _merge_file_results(self, gen, files, files_only):
        if gen != self._query_gen or not self.get_visible() or self._streaming:
            return False
        self._results = list(files)
        self._populate_results()
        return False

    def _merge_results(self, gen, new_results, kinds):
        if gen != self._query_gen or not self.get_visible() or self._streaming:
            return False
        if not new_results:
            return False
        base = [r for r in self._results if r.kind not in kinds]
        non_ai = [r for r in base if r.kind != "ai"]
        ai = [r for r in base if r.kind == "ai"]
        combined = non_ai + list(new_results) + ai
        combined.sort(key=lambda r: r.score, reverse=True)
        self._results = combined
        self._populate_results()
        return False

    def _populate_results(self):
        child = self.results_list.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.results_list.remove(child)
            child = nxt

        if not self._results:
            self.results_revealer.set_reveal_child(False)
            return

        for res in self._results:
            self.results_list.append(self._make_result_row(res))
        first = self.results_list.get_row_at_index(0)
        if first is not None:
            self.results_list.select_row(first)
        if not self.response_revealer.get_reveal_child():
            self.results_revealer.set_reveal_child(True)

    def _make_result_row(self, res) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row._result = res
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        box.add_css_class("result-row")
        if res.gicon is not None:
            img = Gtk.Image.new_from_gicon(res.gicon)
        else:
            img = Gtk.Image.new_from_icon_name(res.icon_name)
        img.set_pixel_size(22)
        box.append(img)
        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        texts.set_hexpand(True)
        title = Gtk.Label(label=res.title, xalign=0)
        title.add_css_class("result-title")
        title.set_ellipsize(3)
        sub = Gtk.Label(label=res.subtitle, xalign=0)
        sub.add_css_class("result-subtitle")
        texts.append(title)
        texts.append(sub)
        box.append(texts)
        kind_label = {
            "window": "⤢ WIN",
            "clip": "📋 CLIP",
            "clip-empty": "📋 CLIP",
            "focus-start": "🎯 FOCUS",
            "focus-stop": "🎯 FOCUS",
            "focus-report": "🎯 FOCUS",
            "focus-snooze": "🎯 FOCUS",
            "focus-back": "🎯 FOCUS",
            "focus-info": "🎯 FOCUS",
            "watch-off": "👁️ WATCH",
            "task-add": "✓ TODO",
            "task-item": "✓ TODO",
            "habit-item": "🔁 HABIT",
            "task-snooze": "✓ TODO",
            "task-info": "✓ TODO",
            "open-dashboard": "🗔 BOARD",
            "memory-add": "🧠 MEMORY",
            "memory-info": "🧠 MEMORY",
            "agenda-event": "📅 GCAL",
            "agenda-task": "✓ GTASK",
            "agenda-mail": "✉ MAIL",
            "google-connect": "📅 GOOGLE",
            "google-reauth": "📅 GOOGLE",
            "google-info": "📅 GOOGLE",
        }.get(res.kind, res.kind.upper())
        kind = Gtk.Label(label=kind_label)
        kind.add_css_class("result-kind")
        box.append(kind)
        if res.kind == "file" and res.path:
            self._attach_file_drag(box, res)
        row.set_child(box)
        return row

    def _on_row_activated(self, _list, row):
        self._activate_result(getattr(row, "_result", None))

    def _on_submit(self, _entry):
        if not self._page_ready or self._streaming:
            return
        row = self.results_list.get_selected_row()
        res = getattr(row, "_result", None) if row else None
        if res is None and self._results:
            res = self._results[0]
        if res is None:
            text = self.entry.get_text().strip()
            if text:
                self._ask_ai(text)
            return
        self._activate_result(res)

    def _activate_result(self, res):
        if res is None:
            return
        if res.kind == "terminal":
            text = self.entry.get_text().strip()
            cmd = text[1:].strip() if text.startswith("$") else ""
            self._show_terminal(cmd)
            return
        if res.kind == "agent":
            text = self.entry.get_text().strip()
            self._run_agent(text[1:].strip() if text.startswith(">") else text)
            return
        if res.kind == "page":
            self._ask_page(self._page_query(self.entry.get_text().strip()) or "")
            return
        if res.kind == "ai":
            text = self.entry.get_text().strip()
            if self._mentions_page(text) and browser.tabs_available():
                self._ask_page(text)
            else:
                self._ask_ai(text)
            return
        if res.kind == "focus-start":
            self._start_focus(res.path or "")
            return
        if res.kind == "focus-stop":
            self._stop_focus()
            return
        if res.kind == "watch-off":
            self._set_watch(False)
            self.hide_overlay()
            return
        if res.kind == "focus-report":
            self._focus_report(float(res.path or "8"))
            return
        if res.kind == "focus-snooze":
            self._guardian.snooze(int(res.path or "600"))
            self.hide_overlay()
            return
        if res.kind == "focus-back":
            self._guardian.snooze(120)  # brief grace so it doesn't re-nudge instantly
            self.hide_overlay()
            return
        if res.kind == "focus-info":
            self.hide_overlay()
            return
        if res.kind == "task-add":
            self._add_task(res.path or "")
            return
        if res.kind in ("task-item", "habit-item"):
            try:
                self._tasks.complete(int(res.path))
            except (TypeError, ValueError):
                pass
            self._show_tasks()  # stay open, show the list update
            return
        if res.kind == "task-snooze":
            spec = res.path or ""
            ids_part, _, when = spec.partition(":")
            secs = 86400 if when == "tomorrow" else int(when or "3600")
            for tid in ids_part.split(","):
                if tid:
                    self._tasks.snooze(int(tid), secs)
            self.hide_overlay()
            return
        if res.kind == "memory-add":
            from . import memory
            memory.get_store().add(res.path or "", source="user")
            self.entry.set_text("")
            self.response_revealer.set_reveal_child(True)
            self.new_btn.set_visible(True)
            from .render import render_markdown
            self._eval(f"startAssistant(); updateAssistant({json.dumps(render_markdown('🧠 Got it — I’ll remember that. Manage everything I know in **memory** (the dashboard).'))}); finishAssistant();")
            return
        if res.kind == "memory-info":
            self.hide_overlay()
            return
        if res.kind in ("google-connect", "google-reauth"):
            self._google_connect()
            return
        if res.kind in ("agenda-event", "agenda-task", "agenda-mail"):
            Gio.AppInfo.launch_default_for_uri(res.path or "https://calendar.google.com/", None)
            self.hide_overlay()
            return
        if res.kind == "google-info":
            self.hide_overlay()
            return
        if res.kind == "open-dashboard":
            self._open_dashboard("tasks")
            return
        if res.kind == "task-info":
            self.hide_overlay()
            return
        if res.kind == "calc":
            Gdk.Display.get_default().get_clipboard().set(res.title.lstrip("= ").strip())
            self.hide_overlay()
            return
        if res.kind == "action" and res.danger:
            self._confirm_and_run(res)
            return
        try:
            if res.activate:
                res.activate()
        except Exception:
            pass
        self.hide_overlay()

    def _confirm_and_run(self, res):
        dialog = Gtk.AlertDialog()
        dialog.set_message(res.title + "?")
        dialog.set_detail("This will affect your session.")
        dialog.set_buttons(["Cancel", res.title])
        dialog.set_cancel_button(0)
        dialog.set_default_button(0)

        def on_choice(dlg, result):
            try:
                choice = dlg.choose_finish(result)
            except Exception:
                return
            if choice == 1 and res.activate:
                res.activate()
                self.hide_overlay()

        dialog.choose(self, None, on_choice)

    def _ask_ai(self, text: str):
        if not text:
            return
        self.results_revealer.set_reveal_child(False)
        self.entry.set_text("")
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        self._eval(f"addUser({json.dumps(text)}); startAssistant();")
        self._begin_stream(text)

    @staticmethod
    def _page_query(text: str):
        low = text.lower()
        for pref in ("@page", "@tab"):
            if low.startswith(pref):
                return text[len(pref):].strip()
        return None

    @staticmethod
    def _mentions_page(text: str) -> bool:
        low = text.lower()
        return any(p in low for p in (
            "this page", "this tab", "this article", "current page",
            "current tab", "the page i", "this site", "this website",
        ))

    def _ask_page(self, question: str):
        if not question or self._streaming:
            return
        self.results_revealer.set_reveal_child(False)
        self.entry.set_text("")
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        self._eval(f"addUser({json.dumps(question)}); startAssistant();")
        self._eval("updateAssistant('<p><em>Reading the current page…</em></p>');")

        def fetch():
            page = browser.get_active_page()
            GLib.idle_add(self._page_fetched, question, page)

        threading.Thread(target=fetch, daemon=True).start()

    def _page_fetched(self, question: str, page):
        if not page or not (page.get("text") or "").strip():
            msg = ("Couldn't read the current page. Make sure a normal browser "
                   "tab is focused (not chrome:// or the new-tab page) and the "
                   "extension is loaded.")
            self._eval(f"updateAssistant({json.dumps('<p>' + msg + '</p>')}); finishAssistant();")
            return False
        text = page.get("text", "")[:12000]
        prompt = (
            "You are answering a question about a web page the user is currently viewing. "
            "Use the page content below as the source of truth.\n\n"
            f"PAGE TITLE: {page.get('title', '')}\n"
            f"URL: {page.get('url', '')}\n\n"
            f"PAGE CONTENT:\n{text}\n\n"
            f"QUESTION: {question}\n\n"
            "Answer concisely in Markdown, based on the page content above."
        )
        self._begin_stream(prompt)
        return False

    # ---- Embedded terminal --------------------------------------------------
    def _ensure_terminal(self) -> bool:
        if self._terminal is not None:
            return True
        if not terminal.available():
            return False
        term = terminal.make_terminal()
        if term is None:
            return False
        term.set_size_request(-1, 360)
        self._terminal = term
        self.term_revealer.set_child(term)
        return True

    def _show_terminal(self, command: str = ""):
        if not self._ensure_terminal():
            self.response_revealer.set_reveal_child(True)
            self._eval("startAssistant(); updateAssistant('<p>Terminal needs the GTK4 VTE "
                       "widget. Install it:</p><pre><code>sudo apt-get install -y "
                       "gir1.2-vte-3.91 libvte-2.91-gtk4-0</code></pre><p>then restart "
                       "the daemon.</p>'); finishAssistant();")
            self.new_btn.set_visible(True)
            self.entry.set_text("")
            return
        self.results_revealer.set_reveal_child(False)
        self.response_revealer.set_reveal_child(False)
        self.entry.set_text("")
        self.term_revealer.set_reveal_child(True)
        self.term_btn.add_css_class("recording")
        if command:
            self._terminal.feed_child((command + "\n").encode("utf-8"))
        self._terminal.grab_focus()

    def _hide_terminal(self):
        self.term_revealer.set_reveal_child(False)
        self.term_btn.remove_css_class("recording")
        self.entry.grab_focus()

    def _toggle_terminal(self):
        if self.term_revealer.get_reveal_child():
            self._hide_terminal()
        else:
            self._show_terminal()

    # ---- Agentic mode -------------------------------------------------------
    def _agent_alias(self) -> str:
        m = self._router.model_id
        return m.split(":", 1)[1] if m.startswith("claude:") else "default"

    def _run_agent(self, task: str):
        if not task or self._streaming:
            return
        first = self._agent_session is None
        if first:
            self._agent_session = str(uuid.uuid4())
        self._agent_backend = ClaudeAgentBackend(self._agent_alias(), self._agent_session, first)

        self.results_revealer.set_reveal_child(False)
        self.entry.set_text("")
        self.response_revealer.set_reveal_child(True)
        self.new_btn.set_visible(True)
        self.stop_btn.set_visible(True)
        self._eval(f"addUser({json.dumps('▸ ' + task)}); startAssistant(); agentBusy('Thinking…');")

        self._streaming = True
        self._glow_wake()
        self._set_glow_busy(True)
        self._md_buffer = ""
        self._dirty = False
        if self._render_timer_id is None:
            self._render_timer_id = GLib.timeout_add(RENDER_INTERVAL_MS, self._tick_render)

        self._agent_backend.run(
            task,
            on_event=lambda ev: GLib.idle_add(self._agent_event, ev),
            on_done=lambda err=None: GLib.idle_add(self._agent_finish, err),
        )

    def _agent_event(self, ev):
        t = ev.get("t")
        if t == "text":
            self._md_buffer += ev.get("text", "")
            self._dirty = True
        elif t == "tool":
            kind = ev.get("kind", "tool")
            label = ev.get("label", "")
            self._eval(f"agentTool({json.dumps(kind)}, {json.dumps(label)}); agentBusy({json.dumps(label)});")
        return False

    def _agent_finish(self, err):
        self._streaming = False
        self._set_glow_busy(False)
        self._glow_sleep()
        self.stop_btn.set_visible(False)
        if err and err != "stopped":
            self._eval(f"showError({json.dumps(err)});")
        elif err == "stopped":
            self._eval("agentTool('tool', 'Stopped by you');")
        return False

    def _stop_agent(self):
        if self._agent_backend:
            self._agent_backend.stop()
        self.stop_btn.set_visible(False)

    def _agent_permission(self, info: dict) -> bool:
        result = {"v": False}
        ev = threading.Event()

        def show():
            kind = info.get("kind")
            cmd = info.get("command", "")
            files = info.get("files", [])
            title = "Allow file deletion?" if kind == "delete" else "Allow system file change?"
            detail = cmd
            if files:
                detail += "\n\nAffected:\n" + "\n".join(files)
            dlg = Gtk.AlertDialog()
            dlg.set_modal(True)
            dlg.set_message(title)
            dlg.set_detail(detail)
            dlg.set_buttons(["Deny", "Allow"])
            dlg.set_cancel_button(0)
            dlg.set_default_button(0)

            def on_choice(d, res):
                try:
                    result["v"] = (d.choose_finish(res) == 1)
                except Exception:
                    result["v"] = False
                ev.set()

            parent = self if self.get_visible() else None
            dlg.choose(parent, None, on_choice)
            return False

        GLib.idle_add(show)
        ev.wait(110)
        return result["v"]

    def _begin_stream(self, prompt: str):
        self._streaming = True
        self._glow_wake()           # rim returns…
        self._set_glow_busy(True)   # …and warms while thinking
        self._md_buffer = ""
        self._dirty = False
        if self._render_timer_id is None:
            self._render_timer_id = GLib.timeout_add(RENDER_INTERVAL_MS, self._tick_render)
        self._router.stream(
            prompt,
            on_chunk=lambda c: GLib.idle_add(self._push_chunk, c),
            on_done=lambda err=None: GLib.idle_add(self._on_done, err),
        )

    def _push_chunk(self, chunk: str):
        self._md_buffer += chunk
        self._dirty = True
        return False

    def _tick_render(self):
        if self._dirty:
            html = render_markdown(self._md_buffer)
            self._eval(f"updateAssistant({json.dumps(html)});")
            self._dirty = False
        if not self._streaming:
            self._eval("finishAssistant();")
            self._render_timer_id = None
            return False
        return True

    def _on_done(self, err):
        self._streaming = False
        self._set_glow_busy(False)
        self._glow_sleep()          # answer's here — fade out so you can read
        if err:
            self._eval(f"showError({json.dumps(err)});")
        return False

    def _new_chat(self):
        if self._agent_backend:
            self._agent_backend.stop()
        self._agent_session = None
        self._router.reset()
        self._eval("clearConvo();")
        self.response_revealer.set_reveal_child(False)
        self.new_btn.set_visible(False)
        self.stop_btn.set_visible(False)
        self.entry.grab_focus()
        self._glow_wake()  # back to the calm ready glow

    def _toggle_recording(self):
        if self._streaming or self._transcribing:
            return
        if self._recorder.is_recording:
            self._stop_recording_and_transcribe()
        else:
            self._start_recording()

    def _start_recording(self):
        try:
            self._recorder.start()
        except Exception as e:
            self.entry.set_placeholder_text(f"Mic error: {e}")
            return
        self._rec_seconds = 0
        self.mic_btn.add_css_class("recording")
        self.entry.set_editable(False)
        self.entry.set_text("")
        self.entry.set_placeholder_text("Listening… 0:00")
        self._rec_timer_id = GLib.timeout_add(REC_TICK_MS, self._tick_rec)

    def _tick_rec(self):
        self._rec_seconds += REC_TICK_MS / 1000
        s = int(self._rec_seconds)
        self.entry.set_placeholder_text(f"Listening… {s // 60}:{s % 60:02d}")
        if self._rec_seconds >= 60:
            self._stop_recording_and_transcribe()
            return False
        return True

    def _stop_recording_and_transcribe(self):
        if self._rec_timer_id is not None:
            GLib.source_remove(self._rec_timer_id)
            self._rec_timer_id = None
        self.mic_btn.remove_css_class("recording")
        wav = self._recorder.stop_and_get_wav()
        if not wav:
            self.entry.set_editable(True)
            self.entry.set_placeholder_text(self._saved_placeholder)
            return
        self._transcribing = True
        self.entry.set_placeholder_text("Transcribing…")
        self.mic_btn.add_css_class("working")
        transcribe_async(
            wav,
            on_done=lambda text, err: GLib.idle_add(self._on_transcript, text, err),
            on_status=lambda msg: GLib.idle_add(self._set_voice_status, msg),
        )

    def _set_voice_status(self, msg: str):
        self.entry.set_placeholder_text(msg)
        return False

    def _on_transcript(self, text, err):
        self._transcribing = False
        self.mic_btn.remove_css_class("working")
        self.entry.set_editable(True)
        self.entry.set_placeholder_text(self._saved_placeholder)
        if err:
            self.entry.set_placeholder_text(f"Transcribe error: {err}")
            return False
        if not text:
            return False
        self._ask_ai(text)
        return False
