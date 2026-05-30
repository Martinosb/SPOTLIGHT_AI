"""Dashboard — a full-size, resizable app window for managing tasks/habits and
reading focus reports. Complements the quick-capture overlay: same data (the
shared TaskManager + FocusGuardian), more room.

Three tabs (Adw.ViewStack + view switcher): Tasks, Habits, Report. Tasks and
Habits are rebuilt from SQLite on every change so the view always matches the
store. Report renders the AI focus narrative (WebKit) plus quick native stats.
"""

from __future__ import annotations

import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("WebKit", "6.0")
from gi.repository import Adw, Gdk, GLib, Gtk, WebKit

from .render import render_markdown

_REPORT_DOC = """<!DOCTYPE html><html><head><meta charset="utf-8"><style>
:root {{ color-scheme: dark; }}
html,body {{ margin:0; padding:18px 26px; background:#1b1b1f; color:#ececef;
  font:15px/1.6 -apple-system,"Inter","Segoe UI",system-ui,sans-serif; }}
h1,h2,h3 {{ color:#fff; }} h2 {{ font-size:18px; margin:18px 0 6px; }}
a {{ color:#8ab4ff; }} code {{ background:rgba(255,255,255,.07); padding:1px 5px; border-radius:5px; }}
ul {{ padding-left:20px; }} li {{ margin:3px 0; }}
em {{ color:#9aa0a6; }} strong {{ color:#fff; }}
hr {{ border:none; border-top:1px solid rgba(255,255,255,.1); margin:18px 0; }}
</style></head><body>{body}</body></html>"""


def _fmt_due(due) -> str:
    if not due:
        return ""
    now = time.time()
    d = datetime.fromtimestamp(due)
    if due < now:
        mins = int((now - due) / 60)
        if mins < 60:
            return f"overdue {mins}m"
        if mins < 1440:
            return f"overdue {mins // 60}h"
        return f"overdue {mins // 1440}d"
    if datetime.fromtimestamp(now).date() == d.date():
        return "due " + d.strftime("%-I:%M %p").lower()
    return "due " + d.strftime("%a %-d %b, %-I:%M%p").lower()


class DashboardWindow(Adw.ApplicationWindow):
    def __init__(self, task_mgr, guardian, **kwargs):
        super().__init__(**kwargs)
        self._tasks = task_mgr
        self._guardian = guardian
        self._report_hours = 24
        self.set_title("AI Spotlight — Dashboard")
        self.set_default_size(820, 720)

        self._stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(stack=self._stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header = Adw.HeaderBar()
        header.set_title_widget(switcher)

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(self._stack)
        self.set_content(toolbar)

        self._tasks_box = self._scroll_clamp()
        self._habits_box = self._scroll_clamp()
        self._agenda_box = self._scroll_clamp()
        self._memory_box = self._scroll_clamp()
        self._stack.add_titled_with_icon(
            self._tasks_box[0], "tasks", "Tasks", "view-list-symbolic")
        self._stack.add_titled_with_icon(
            self._habits_box[0], "habits", "Habits", "media-playlist-repeat-symbolic")
        self._stack.add_titled_with_icon(
            self._agenda_box[0], "agenda", "Agenda", "x-office-calendar-symbolic")
        self._stack.add_titled_with_icon(
            self._memory_box[0], "memory", "Memory", "emblem-favorite-symbolic")
        self._stack.add_titled_with_icon(
            self._build_report_page(), "report", "Report", "x-office-document-symbolic")

        self._stack.connect("notify::visible-child-name", self._on_tab_changed)
        self.refresh()

    # ---- scaffolding -------------------------------------------------------
    @staticmethod
    def _scroll_clamp():
        scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        clamp = Adw.Clamp(maximum_size=620, margin_top=18, margin_bottom=18,
                          margin_start=12, margin_end=12)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        clamp.set_child(box)
        scroll.set_child(clamp)
        return scroll, box

    @staticmethod
    def _clear(box):
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _on_tab_changed(self, *_):
        if self._stack.get_visible_child_name() == "report":
            self._load_report()

    def refresh(self):
        self._build_tasks()
        self._build_habits()
        self._build_memory()
        self._build_agenda()

    # ---- Tasks tab ---------------------------------------------------------
    def _build_tasks(self):
        box = self._tasks_box[1]
        self._clear(box)

        add_group = Adw.PreferencesGroup()
        entry = Adw.EntryRow(title="Add a task…   (e.g.  submit essay !fri 5pm)")
        entry.connect("entry-activated", self._on_add_task)
        add_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        add_btn.add_css_class("flat")
        add_btn.connect("clicked", lambda *_: self._on_add_task(entry))
        entry.add_suffix(add_btn)
        add_group.add(entry)
        box.append(add_group)

        groups = self._tasks.all_open_grouped()
        sections = [
            ("⚠ Overdue", groups["overdue"]),
            ("Today", groups["today"]),
            ("Upcoming", groups["upcoming"]),
            ("No date", groups["someday"]),
        ]
        empty = True
        for label, items in sections:
            if not items:
                continue
            empty = False
            group = Adw.PreferencesGroup(title=label)
            for it in items:
                group.add(self._task_row(it))
            box.append(group)
        if empty:
            box.append(Adw.StatusPage(
                title="All clear", description="No open tasks. Add one above.",
                icon_name="checkbox-checked-symbolic", vexpand=True))

    def _task_row(self, it) -> Adw.ActionRow:
        star = "★ " if it.get("priority") else ""
        row = Adw.ActionRow(title=star + GLib.markup_escape_text(it["title"]))
        due = _fmt_due(it.get("due"))
        if due:
            row.set_subtitle(due)
            if it.get("due") and it["due"] < time.time():
                row.add_css_class("error")
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        check.connect("toggled", self._on_check_toggled, it["id"], it["title"])
        row.add_prefix(check)
        row.set_activatable_widget(check)
        delete = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER)
        delete.add_css_class("flat")
        delete.set_tooltip_text("Delete")
        delete.connect("clicked", lambda _b, tid=it["id"]: self._delete(tid))
        row.add_suffix(delete)
        return row

    # ---- Habits tab --------------------------------------------------------
    def _build_habits(self):
        box = self._habits_box[1]
        self._clear(box)
        habits = self._tasks.all_habits()
        if not habits:
            box.append(Adw.StatusPage(
                title="No habits yet",
                description="Add one from the overlay:  + read 10 pages @daily",
                icon_name="media-playlist-repeat-symbolic", vexpand=True))
            return
        due = [h for h in habits if h["due_today"]]
        other = [h for h in habits if not h["due_today"]]
        if due:
            g = Adw.PreferencesGroup(title="Today")
            for h in due:
                g.add(self._habit_row(h))
            box.append(g)
        if other:
            g = Adw.PreferencesGroup(title="Other days")
            for h in other:
                g.add(self._habit_row(h))
            box.append(g)

    def _habit_row(self, h) -> Adw.ActionRow:
        recur = {"daily": "Every day", "weekly": "Weekly"}.get(
            h["recur"], "Weekly") if h["recur"] else ""
        row = Adw.ActionRow(title=GLib.markup_escape_text(h["title"]), subtitle=recur)
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER, active=h["done"])
        # Sensitive only when it's due today and not yet done — a done habit
        # shows ticked but can't be un-ticked (there's no "uncomplete").
        check.set_sensitive(h["due_today"] and not h["done"])
        check.connect("toggled", self._on_check_toggled, h["id"], h["title"])
        row.add_prefix(check)
        row.set_activatable_widget(check)
        delete = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER)
        delete.add_css_class("flat")
        delete.connect("clicked", lambda _b, tid=h["id"]: self._delete(tid))
        row.add_suffix(delete)
        return row

    # ---- Agenda tab --------------------------------------------------------
    def _build_agenda(self):
        from . import google_ctx
        box = self._agenda_box[1]
        self._clear(box)
        if not google_ctx.configured() or not google_ctx.authorized():
            status = Adw.StatusPage(
                title="Connect Google",
                description=("Read-only Calendar and Gmail. Save your Google 'Desktop app' "
                             "OAuth JSON to ~/.config/ai-spotlight/google_client.json, then connect."
                             if not google_ctx.configured() else
                             "Authorize read-only access to your Calendar and Gmail."),
                icon_name="x-office-calendar-symbolic", vexpand=True)
            btn = Gtk.Button(label="Connect Google account", halign=Gtk.Align.CENTER)
            btn.add_css_class("suggested-action")
            btn.set_sensitive(google_ctx.configured())
            btn.connect("clicked", self._on_connect_google)
            status.set_child(btn)
            box.append(status)
            return
        # Loading placeholder, then fetch off-thread.
        box.append(Adw.StatusPage(title="Loading…", icon_name="content-loading-symbolic",
                                  vexpand=True))

        def run():
            events = google_ctx.upcoming_events(hours=168, max_results=20)
            mail = google_ctx.unread_mail(max_results=12)
            GLib.idle_add(self._fill_agenda, events, mail)

        threading.Thread(target=run, daemon=True).start()

    def _fill_agenda(self, events, mail):
        from . import google_ctx
        box = self._agenda_box[1]
        self._clear(box)
        if events:
            g = Adw.PreferencesGroup(title="Upcoming")
            for e in events:
                row = Adw.ActionRow(title=GLib.markup_escape_text(e["summary"]))
                sub = google_ctx.fmt_event_time(e["start"], e["all_day"])
                if e["location"]:
                    sub += f"  ·  {e['location']}"
                row.set_subtitle(sub)
                g.add(row)
            box.append(g)
        if mail:
            g = Adw.PreferencesGroup(title="Unread / important mail")
            for m in mail:
                row = Adw.ActionRow(title=GLib.markup_escape_text(m["subject"]))
                row.set_subtitle(GLib.markup_escape_text(f"{m['from']} — {m['snippet']}"))
                g.add(row)
            box.append(g)
        if not events and not mail:
            box.append(Adw.StatusPage(title="All clear",
                                      description="No upcoming events or unread mail.",
                                      icon_name="x-office-calendar-symbolic", vexpand=True))
        return False

    def _on_connect_google(self, _btn):
        from . import google_ctx
        _btn.set_sensitive(False)
        _btn.set_label("Opening browser…")

        def run():
            google_ctx.authorize()
            GLib.idle_add(self._build_agenda)

        threading.Thread(target=run, daemon=True).start()

    # ---- Memory tab --------------------------------------------------------
    def _build_memory(self):
        from . import memory
        store = memory.get_store()
        box = self._memory_box[1]
        self._clear(box)

        # Add + privacy switch.
        top = Adw.PreferencesGroup(
            title="What I know about you",
            description="Used to personalize help. Auto-learned facts say “learned”. "
                        "Edit or delete anything — it's yours.")
        entry = Adw.EntryRow(title="Tell me something to remember…")
        entry.connect("entry-activated", self._on_add_memory)
        add_btn = Gtk.Button(icon_name="list-add-symbolic", valign=Gtk.Align.CENTER)
        add_btn.add_css_class("flat")
        add_btn.connect("clicked", lambda *_: self._on_add_memory(entry))
        entry.add_suffix(add_btn)
        top.add(entry)
        switch = Adw.SwitchRow(
            title="Share memory with cloud models",
            subtitle="When off, only local models see your memory. Local always learns privately.",
            active=store.allow_cloud())
        switch.connect("notify::active",
                       lambda sw, _p: memory.MemoryStore.set_allow_cloud(sw.get_active()))
        top.add(switch)
        box.append(top)

        grouped = store.list_grouped()
        if not grouped:
            box.append(Adw.StatusPage(
                title="Nothing yet",
                description="Tell me about yourself, or just chat — I'll learn as we go.",
                icon_name="emblem-favorite-symbolic", vexpand=True))
            return
        order = ["identity", "academics", "goals", "projects", "people",
                 "preferences", "health", "faith", "note"]
        for cat in order:
            items = grouped.get(cat)
            if not items:
                continue
            group = Adw.PreferencesGroup(title=cat.capitalize())
            for m in items:
                group.add(self._memory_row(m))
            box.append(group)

        forget = Gtk.Button(label="Forget everything", halign=Gtk.Align.CENTER,
                            margin_top=8)
        forget.add_css_class("destructive-action")
        forget.connect("clicked", lambda *_: self._confirm_forget_all())
        box.append(forget)

    def _memory_row(self, m) -> Adw.ActionRow:
        row = Adw.ActionRow(title=GLib.markup_escape_text(m["content"]))
        row.set_subtitle("learned" if m["source"] == "auto" else "you told me")
        pin = Gtk.ToggleButton(icon_name="view-pin-symbolic", valign=Gtk.Align.CENTER,
                               active=bool(m["pinned"]), tooltip_text="Pin (always remembered)")
        pin.add_css_class("flat")
        pin.connect("toggled", lambda b, mid=m["id"]: self._pin_memory(mid, b.get_active()))
        row.add_suffix(pin)
        delete = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER)
        delete.add_css_class("flat")
        delete.connect("clicked", lambda _b, mid=m["id"]: self._delete_memory(mid))
        row.add_suffix(delete)
        return row

    def _on_add_memory(self, entry):
        text = entry.get_text().strip()
        if text:
            from . import memory
            memory.get_store().add(text, source="user")
            entry.set_text("")
            self._build_memory()

    def _pin_memory(self, mem_id, pinned):
        from . import memory
        memory.get_store().update(mem_id, pinned=pinned)

    def _delete_memory(self, mem_id):
        from . import memory
        memory.get_store().delete(mem_id)
        self._build_memory()

    def _confirm_forget_all(self):
        dialog = Gtk.AlertDialog()
        dialog.set_modal(True)
        dialog.set_message("Forget everything?")
        dialog.set_detail("This permanently deletes everything the assistant has learned about you.")
        dialog.set_buttons(["Cancel", "Forget all"])
        dialog.set_cancel_button(0)
        dialog.set_default_button(0)

        def on_choice(dlg, result):
            try:
                if dlg.choose_finish(result) == 1:
                    from . import memory
                    memory.get_store().forget_all()
                    self._build_memory()
            except Exception:
                pass

        dialog.choose(self, None, on_choice)

    # ---- Report tab --------------------------------------------------------
    def _build_report_page(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                      margin_top=12, margin_bottom=12, margin_start=16, margin_end=16)
        today_btn = Gtk.ToggleButton(label="Today", active=True)
        week_btn = Gtk.ToggleButton(label="This week", group=today_btn)
        today_btn.connect("toggled", self._set_period, 24)
        week_btn.connect("toggled", self._set_period, 168)
        regen = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Regenerate")
        regen.connect("clicked", lambda *_: self._load_report())
        self._stats = Gtk.Label(xalign=0, hexpand=True)
        self._stats.add_css_class("dim-label")
        bar.append(today_btn)
        bar.append(week_btn)
        bar.append(self._stats)
        bar.append(regen)
        outer.append(bar)

        self._report_web = WebKit.WebView(vexpand=True)
        self._report_web.set_background_color(Gdk.RGBA(red=0.106, green=0.106, blue=0.122, alpha=1))
        self._report_web.load_html(_REPORT_DOC.format(
            body="<p><em>Select a period and the report will appear here.</em></p>"), "file:///")
        outer.append(self._report_web)
        return outer

    def _set_period(self, btn, hours):
        if btn.get_active():
            self._report_hours = hours
            self._load_report()

    def _load_report(self):
        ts = self._tasks.summary(self._report_hours)
        self._stats.set_text(
            f"  ✓ {len(ts['done'])} tasks done · {len(ts['habits_done'])} habit check-ins · "
            f"{ts['still_open']} still open")
        self._report_web.load_html(_REPORT_DOC.format(
            body="<p><em>Analyzing your activity…</em></p>"), "file:///")
        self._guardian.report_async(
            self._report_hours, lambda md: GLib.idle_add(self._show_report, md))

    def _show_report(self, md):
        self._report_web.load_html(_REPORT_DOC.format(body=render_markdown(md)), "file:///")
        return False

    # ---- mutations ---------------------------------------------------------
    def _on_add_task(self, entry):
        text = entry.get_text().strip()
        if text:
            self._tasks.add(text)
            entry.set_text("")
            self._build_tasks()

    def _on_check_toggled(self, check, task_id, title):
        # Only confirm when ticking ON. A cancel reverts the box (which fires
        # toggled again, but get_active() is False then, so it's ignored).
        if not check.get_active():
            return
        dialog = Gtk.AlertDialog()
        dialog.set_modal(True)
        dialog.set_message("Mark as done?")
        dialog.set_detail(f"“{title}” will be completed.")
        dialog.set_buttons(["Cancel", "Mark done"])
        dialog.set_cancel_button(0)
        dialog.set_default_button(1)

        def on_choice(dlg, result):
            try:
                choice = dlg.choose_finish(result)
            except Exception:
                choice = 0
            if choice == 1:
                self._complete(task_id)
            else:
                check.set_active(False)  # revert

        dialog.choose(self, None, on_choice)

    def _complete(self, task_id):
        self._tasks.complete(task_id)
        GLib.timeout_add(180, self._refresh_lists)  # let the toggle animation show

    def _delete(self, task_id):
        self._tasks.delete(task_id)
        self._refresh_lists()

    def _refresh_lists(self):
        self._build_tasks()
        self._build_habits()
        return False
