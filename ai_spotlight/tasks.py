"""Tasks & Day — to-dos, deadlines, and daily habits with firm proactive
reminders.

A single local store (SQLite, alongside the activity log) for:
  * tasks — one-off to-dos, optionally with a due date/deadline and priority,
  * habits — recurring items (daily/weekly/specific weekday) checked off per day.

Quick-capture grammar (typed after `+` in the overlay):
    + submit CS assignment !fri 5pm     → task due Friday 17:00
    + read 10 pages @daily              → daily habit
    + * email supervisor                → high-priority task (pinned to today)
    + buy textbook #school !tomorrow    → task, tag 'school', due tomorrow

A reminder timer runs in the daemon (always, no focus session needed) and
firmly pops the overlay for overdue / due-soon tasks and habits still pending
late in the day, throttled per item so it presses without nagging.

Storage stays flat: rows live in SQLite, queried on demand, never held in
memory beyond the current view.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from gi.repository import GLib

DB_PATH = Path.home() / ".local" / "share" / "ai-spotlight" / "activity.db"

REMINDER_INTERVAL = 300   # seconds between reminder checks
DUE_SOON_SECS = 3600      # "due soon" window (1h)
ITEM_COOLDOWN = 7200      # don't re-nag the same item within 2h
NUDGE_COOLDOWN = 1200     # global: at most one task popup per 20 min
HABIT_EVENING_HOUR = 19   # start reminding about pending habits from 7pm

_WEEKDAYS = {
    "mon": 0, "monday": 0, "tue": 1, "tues": 1, "tuesday": 1, "wed": 2, "weds": 2,
    "wednesday": 2, "thu": 3, "thur": 3, "thurs": 3, "thursday": 3, "fri": 4,
    "friday": 4, "sat": 5, "saturday": 5, "sun": 6, "sunday": 6,
}


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _parse_time(s: str) -> tuple[int, int] | None:
    # A time must be explicit: "5pm", "5:30pm", or "17:00". This avoids
    # mistaking the digits in "in 3 days" or "2026-06-01" for a clock time.
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", s)
    if m:
        h, mins, ap = int(m.group(1)), int(m.group(2)), m.group(3)
    else:
        m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", s)
        if not m:
            return None
        h, mins, ap = int(m.group(1)), 0, m.group(2)
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    if 0 <= h <= 23 and 0 <= mins <= 59:
        return h, mins
    return None


def parse_due(expr: str) -> float | None:
    """Best-effort natural deadline parser. Returns a unix ts or None."""
    s = expr.strip().lower()
    if not s:
        return None
    now = datetime.now()
    t = _parse_time(s)
    hour, minute = (t if t else (23, 59))  # default: end of day
    base: datetime | None = None

    if "tonight" in s:
        base = now.replace(hour=t[0] if t else 20, minute=t[1] if t else 0)
    elif "today" in s:
        base = now
    elif "tomorrow" in s or "tmrw" in s or re.search(r"\btom\b", s):
        base = now + timedelta(days=1)
    elif "next week" in s:
        base = now + timedelta(days=7)
    else:
        m = re.search(r"in\s+(\d+)\s*(h|hour|hours|d|day|days|w|week|weeks)", s)
        if m:
            n, unit = int(m.group(1)), m.group(2)
            if unit.startswith("h"):
                return (now + timedelta(hours=n)).timestamp()
            if unit.startswith("w"):
                base = now + timedelta(weeks=n)
            else:
                base = now + timedelta(days=n)
        else:
            m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", s)
            if m:
                base = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            else:
                m = re.search(r"\b(\d{1,2})/(\d{1,2})\b", s)
                if m:
                    base = datetime(now.year, int(m.group(2)), int(m.group(1)))
                else:
                    for name, wd in _WEEKDAYS.items():
                        if re.search(rf"\b{name}\b", s):
                            ahead = (wd - now.weekday()) % 7
                            if ahead == 0:
                                ahead = 7  # "fri" means the coming Friday
                            base = now + timedelta(days=ahead)
                            break
    if base is None:
        return now.timestamp() if t else None  # a bare time means today
    return base.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()


class TaskManager:
    def __init__(self, nudge_fn):
        # nudge_fn(payload) is called on the GTK main thread to pop a firm
        # reminder. payload = {kind, message, items:[{id,title,due}]}.
        self._nudge = nudge_fn
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self._init_db()
        self._last_reminded: dict[int, float] = {}
        self._last_nudge_ts = 0.0
        self._timer_id = GLib.timeout_add_seconds(REMINDER_INTERVAL, self._tick)

    def _init_db(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'task',   -- 'task' | 'habit'
                    due REAL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'open', -- 'open' | 'done'
                    today TEXT,                          -- yyyy-mm-dd if pinned to a day
                    recur TEXT,                          -- 'daily' | 'weekly' | weekday
                    tags TEXT,
                    created REAL NOT NULL,
                    completed REAL
                );
                CREATE TABLE IF NOT EXISTS habit_log (
                    task_id INTEGER NOT NULL,
                    day TEXT NOT NULL,
                    ts REAL NOT NULL,
                    PRIMARY KEY (task_id, day)
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
                """
            )
            self._db.commit()

    # ---- capture -----------------------------------------------------------
    def add(self, text: str) -> dict | None:
        """Parse the quick-capture grammar and insert a task/habit."""
        raw = text.strip()
        if not raw:
            return None
        priority = 0
        # leading * = high priority, pinned to today
        if raw.startswith("*"):
            priority = 1
            raw = raw[1:].strip()

        recur = None
        m = re.search(r"@(\w+)", raw)
        if m:
            tok = m.group(1).lower()
            if tok in ("daily", "everyday", "day"):
                recur = "daily"
            elif tok in ("weekly", "week"):
                recur = "weekly"
            elif tok in _WEEKDAYS:
                recur = str(_WEEKDAYS[tok])
            raw = (raw[:m.start()] + raw[m.end():]).strip()

        tags = ",".join(re.findall(r"#(\w+)", raw))
        raw = re.sub(r"#\w+", "", raw).strip()

        due = None
        if "!" in raw:
            title, _, due_expr = raw.partition("!")
            due = parse_due(due_expr)
            raw = title.strip()

        title = re.sub(r"\s+", " ", raw).strip()
        if not title:
            return None

        kind = "habit" if recur else "task"
        now = time.time()
        today = _today_str() if (priority or kind == "habit") else None
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO tasks(title,kind,due,priority,status,today,recur,tags,created) "
                "VALUES (?,?,?,?, 'open', ?,?,?,?)",
                (title, kind, due, priority, today, recur, tags, now),
            )
            self._db.commit()
            tid = cur.lastrowid
        return {"id": tid, "title": title, "kind": kind, "due": due, "recur": recur}

    # ---- mutations ---------------------------------------------------------
    def complete(self, task_id: int):
        with self._lock:
            row = self._db.execute("SELECT kind FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row and row[0] == "habit":
                self._db.execute(
                    "INSERT OR REPLACE INTO habit_log(task_id, day, ts) VALUES (?,?,?)",
                    (task_id, _today_str(), time.time()),
                )
            else:
                self._db.execute(
                    "UPDATE tasks SET status='done', completed=? WHERE id=?",
                    (time.time(), task_id),
                )
            self._db.commit()
        self._last_reminded.pop(task_id, None)

    def delete(self, task_id: int):
        with self._lock:
            self._db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
            self._db.execute("DELETE FROM habit_log WHERE task_id=?", (task_id,))
            self._db.commit()

    def snooze(self, task_id: int, seconds: int):
        with self._lock:
            row = self._db.execute("SELECT due FROM tasks WHERE id=?", (task_id,)).fetchone()
            base = max(time.time(), row[0]) if row and row[0] else time.time()
            self._db.execute("UPDATE tasks SET due=? WHERE id=?", (base + seconds, task_id))
            self._db.commit()
        self._last_reminded[task_id] = time.time()

    def pin_today(self, task_id: int):
        with self._lock:
            self._db.execute("UPDATE tasks SET today=? WHERE id=?", (_today_str(), task_id))
            self._db.commit()

    # ---- queries -----------------------------------------------------------
    def _habit_done_today(self, task_id: int) -> bool:
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM habit_log WHERE task_id=? AND day=?", (task_id, _today_str())
            ).fetchone() is not None

    def _recur_due_today(self, recur: str) -> bool:
        if recur == "daily":
            return True
        wd = datetime.now().weekday()
        if recur == "weekly":
            return wd == 0  # Mondays
        return recur.isdigit() and int(recur) == wd

    def habits_today(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id,title,recur FROM tasks WHERE kind='habit' ORDER BY priority DESC, id"
            ).fetchall()
        out = []
        for tid, title, recur in rows:
            if recur and self._recur_due_today(recur):
                out.append({"id": tid, "title": title, "recur": recur,
                            "done": self._habit_done_today(tid)})
        return out

    def today_view(self) -> dict:
        """Tasks pinned to today or due by end of today, plus overdue, plus habits."""
        now = time.time()
        eod = datetime.now().replace(hour=23, minute=59, second=59).timestamp()
        today = _today_str()
        with self._lock:
            rows = self._db.execute(
                "SELECT id,title,due,priority,today FROM tasks "
                "WHERE kind='task' AND status='open' ORDER BY priority DESC, due IS NULL, due, id"
            ).fetchall()
        overdue, due_today, pinned, upcoming = [], [], [], []
        for tid, title, due, priority, pin in rows:
            item = {"id": tid, "title": title, "due": due, "priority": priority}
            if due and due < now:
                overdue.append(item)
            elif due and due <= eod:
                due_today.append(item)
            elif pin == today:
                pinned.append(item)
            else:
                upcoming.append(item)
        return {
            "overdue": overdue, "due_today": due_today, "pinned": pinned,
            "upcoming": upcoming[:8], "habits": self.habits_today(),
        }

    def all_open_grouped(self) -> dict:
        """Every open task grouped for the full board (no caps)."""
        now = time.time()
        eod = datetime.now().replace(hour=23, minute=59, second=59).timestamp()
        today = _today_str()
        with self._lock:
            rows = self._db.execute(
                "SELECT id,title,due,priority,today FROM tasks "
                "WHERE kind='task' AND status='open' ORDER BY priority DESC, due IS NULL, due, id"
            ).fetchall()
        overdue, today_items, upcoming, someday = [], [], [], []
        for tid, title, due, priority, pin in rows:
            item = {"id": tid, "title": title, "due": due, "priority": priority}
            if due and due < now:
                overdue.append(item)
            elif (due and due <= eod) or pin == today:
                today_items.append(item)
            elif due:
                upcoming.append(item)
            else:
                someday.append(item)
        return {"overdue": overdue, "today": today_items, "upcoming": upcoming, "someday": someday}

    def all_habits(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id,title,recur FROM tasks WHERE kind='habit' ORDER BY priority DESC, id"
            ).fetchall()
        return [{"id": tid, "title": title, "recur": recur,
                 "done": self._habit_done_today(tid),
                 "due_today": bool(recur and self._recur_due_today(recur))}
                for tid, title, recur in rows]

    def recent_done(self, hours: float = 24) -> list[str]:
        since = time.time() - hours * 3600
        with self._lock:
            rows = self._db.execute(
                "SELECT title FROM tasks WHERE status='done' AND completed>=? ORDER BY completed DESC",
                (since,),
            ).fetchall()
        return [r[0] for r in rows]

    def open_count(self) -> int:
        with self._lock:
            return self._db.execute(
                "SELECT COUNT(*) FROM tasks WHERE kind='task' AND status='open'"
            ).fetchone()[0]

    def today_titles(self) -> list[str]:
        """Titles the user is meant to work on today — feeds the focus judge."""
        v = self.today_view()
        titles = [i["title"] for i in v["overdue"] + v["due_today"] + v["pinned"]]
        titles += [h["title"] for h in v["habits"] if not h["done"]]
        return titles

    def summary(self, hours: float) -> dict:
        since = time.time() - hours * 3600
        with self._lock:
            done = self._db.execute(
                "SELECT title FROM tasks WHERE status='done' AND completed>=?", (since,)
            ).fetchall()
            habits = self._db.execute(
                "SELECT t.title FROM habit_log h JOIN tasks t ON t.id=h.task_id WHERE h.ts>=?",
                (since,),
            ).fetchall()
        return {"done": [d[0] for d in done], "habits_done": [h[0] for h in habits],
                "still_open": self.open_count()}

    # ---- reminders ---------------------------------------------------------
    def _tick(self) -> bool:
        try:
            self._check_reminders()
        except Exception:
            pass
        return True  # keep firing

    def _check_reminders(self):
        now = time.time()
        if now - self._last_nudge_ts < NUDGE_COOLDOWN:
            return
        v = self.today_view()
        # Priority 1: overdue. Priority 2: due within the hour.
        candidates: list[dict] = []
        kind = None
        if v["overdue"]:
            candidates, kind = v["overdue"], "overdue"
        elif any(i["due"] and i["due"] - now <= DUE_SOON_SECS for i in v["due_today"]):
            candidates = [i for i in v["due_today"] if i["due"] and i["due"] - now <= DUE_SOON_SECS]
            kind = "due_soon"
        elif datetime.now().hour >= HABIT_EVENING_HOUR:
            pending = [h for h in v["habits"] if not h["done"]]
            if pending:
                candidates, kind = pending, "habits"

        # Respect per-item cooldown so we press without nagging.
        fresh = [c for c in candidates if now - self._last_reminded.get(c["id"], 0) >= ITEM_COOLDOWN]
        if not fresh:
            return
        for c in fresh:
            self._last_reminded[c["id"]] = now
        self._last_nudge_ts = now
        self._nudge({"kind": kind, "items": fresh[:5]})
