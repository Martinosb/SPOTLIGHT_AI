"""Proactive Engine — the assistant reaches out first (Phase 5).

Instead of only answering when asked, the daemon runs a light clock-driven loop
that surfaces:

  * a **morning briefing** — what's on today (tasks, habits, calendar, mail),
  * an **evening review** — what got done and what's still open,

and lets you pull either on demand (`brief`, `review`). It composes from
everything the system already knows — local tasks & habits, Google Calendar /
Gmail / Tasks, and the user's identity/name — then has a model write it in a
warm, concise voice (a LOCAL model when cloud sharing is off, so personal data
never leaves the machine). If the model is unavailable the structured fallback
is shown instead, so a briefing always appears.

Each scheduled briefing fires at most once per day; the firing dates live in
state so a daemon restart never repeats them.
"""

from __future__ import annotations

import threading
from datetime import datetime

from gi.repository import GLib

from . import config

CHECK_INTERVAL = 150     # seconds between clock checks
MORNING_HOUR = 7         # earliest the morning briefing may appear
EVENING_HOUR = 20        # earliest the evening review may appear

BRIEF_SYS = (
    "You are the user's personal assistant writing a short proactive briefing. "
    "Be warm, direct, and concise — a few short sentences or tight bullets, no "
    "filler like 'Here is'. Address the user as 'you' and greet them by their "
    "first name once. Only mention what's in the DATA; never invent events, "
    "mail, or tasks. CRITICAL: a task is 'done' ONLY if it is listed under "
    "'Completed today' — every other task is still OPEN/to-do, so never say or "
    "imply the user finished it. Compare each due date to today's date and call "
    "out anything past due as overdue/late. If there's little to report, say so "
    "briefly and encouragingly. Reply in Markdown."
)

# (data key, human label) in the order they should appear.
_SECTIONS = [
    ("overdue", "Overdue"),
    ("due_today", "Due today"),
    ("planned", "Planned for today"),
    ("gtasks", "Google Tasks"),
    ("events", "On your calendar"),
    ("mail", "Unread / important mail"),
    ("habits", "Habits still pending"),
    ("done", "Completed today"),
]


class ProactiveEngine:
    def __init__(self, deliver_fn, task_mgr, guardian):
        # deliver_fn(kind:str, markdown:str) presents the briefing in the
        # overlay; it is scheduled onto the GTK main thread by the caller.
        self._deliver = deliver_fn
        self._tasks = task_mgr
        self._guardian = guardian
        self._busy = False
        self._timer_id = GLib.timeout_add_seconds(CHECK_INTERVAL, self._tick)

    # ---- scheduling --------------------------------------------------------
    def _tick(self) -> bool:
        try:
            self._maybe_fire()
        except Exception:
            pass
        return True  # keep firing

    def _maybe_fire(self):
        now = datetime.now()
        today = now.strftime("%Y-%m-%d")
        st = config.load_state()
        if EVENING_HOUR > now.hour >= MORNING_HOUR:
            if st.get("brief_morning_date") != today:
                config.save_state({"brief_morning_date": today})
                self.trigger("morning")
        elif now.hour >= EVENING_HOUR:
            if st.get("brief_evening_date") != today:
                config.save_state({"brief_evening_date": today})
                self.trigger("evening")

    # ---- triggers ----------------------------------------------------------
    def trigger(self, kind: str):
        """Compose and deliver a briefing ('morning' | 'evening') off-thread."""
        if self._busy:
            return
        self._busy = True
        threading.Thread(target=self._run, args=(kind,), daemon=True).start()

    def _run(self, kind: str):
        try:
            md = self._compose(kind)
        except Exception:
            md = ""
        self._busy = False
        if md:
            self._deliver(kind, md)

    # ---- data collection ---------------------------------------------------
    def _collect(self, kind: str) -> dict:
        from . import google_ctx

        data: dict[str, list[str]] = {}
        v = self._tasks.today_view()
        data["overdue"] = [i["title"] for i in v["overdue"]]
        data["due_today"] = [i["title"] for i in v["due_today"]]
        data["planned"] = [i["title"] for i in v["pinned"]]
        data["habits"] = [h["title"] for h in v["habits"] if not h["done"]]
        data["events"] = []
        data["gtasks"] = []
        data["mail"] = []

        try:
            if google_ctx.authorized():
                data["events"] = [
                    f"{google_ctx.fmt_event_time(e['start'], e['all_day'])} — {e['summary']}"
                    for e in google_ctx.upcoming_events(hours=24, max_results=6)
                ]
                data["gtasks"] = [
                    t["title"] + (f" (due {google_ctx.fmt_task_due(t['due'])})"
                                  if t.get("due") else "")
                    for t in google_ctx.pending_tasks(max_results=10)
                ]
                if kind == "morning":
                    data["mail"] = [f"{m['from']}: {m['subject']}"
                                    for m in google_ctx.unread_mail(max_results=5)]
        except Exception:
            pass

        if kind == "evening":
            data["done"] = self._tasks.recent_done(hours=16)
        return data

    # ---- rendering ---------------------------------------------------------
    @staticmethod
    def _first_name() -> str:
        name = (config.user_identity().get("name") or "").strip()
        return name.split()[0] if name else ""

    def _facts(self, data: dict) -> str:
        out = []
        for key, label in _SECTIONS:
            items = data.get(key) or []
            if items:
                out.append(f"{label}: " + "; ".join(items))
        return "\n".join(out) if out else "Nothing scheduled or pending."

    def _greeting(self, kind: str) -> str:
        who = self._first_name()
        if kind == "morning":
            return f"🌅 **Good morning{', ' + who if who else ''}.** Here's your day."
        return f"🌙 **Evening check-in{', ' + who if who else ''}.** Here's how today went."

    def _fallback(self, kind: str, data: dict) -> str:
        parts = [self._greeting(kind), ""]
        any_items = False
        for key, label in _SECTIONS:
            items = data.get(key) or []
            if items:
                any_items = True
                parts.append(f"**{label}**")
                parts.extend(f"- {it}" for it in items)
                parts.append("")
        if not any_items:
            parts.append("Nothing on your plate right now — enjoy the clear runway.")
        return "\n".join(parts).strip()

    def _compose(self, kind: str) -> str:
        data = self._collect(kind)
        facts = self._facts(data)
        fallback = self._fallback(kind, data)

        from . import llm, memory
        name = self._first_name()
        now = datetime.now()
        if kind == "morning":
            instruction = ("Write a brief morning briefing for the day ahead. "
                           "Lead with anything overdue or due today.")
        else:
            instruction = ("Write a brief evening review. Report ONLY items under "
                           "'Completed today' as done; everything else is still "
                           "open for tomorrow. If nothing is listed as completed, "
                           "say the day's items are still open — do NOT invent "
                           "completions.")
            if not data.get("done"):
                facts += "\nCompleted today: nothing has been marked done yet."
        prompt = (f"{instruction}\n"
                  f"Today is {now:%A %-d %B %Y}, {now:%-I:%M %p}.\n"
                  f"The user's name is {name or 'the user'}.\n\nDATA:\n{facts}")
        try:
            if memory.MemoryStore.allow_cloud():
                # A briefing runs at most twice a day — spend the stronger model
                # for cleaner reasoning about dates and what's actually overdue.
                out = llm.oneshot(prompt, system=BRIEF_SYS, fast=False, timeout=40)
            else:
                out = llm.oneshot_local(prompt, system=BRIEF_SYS, timeout=45)
        except Exception:
            out = ""
        out = (out or "").strip()
        return out if len(out) >= 12 else fallback
