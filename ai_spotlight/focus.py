"""Focus guardian — logs web/app activity and proactively nudges the user
back on task.

Flow: while a focus session is active, a timer samples the foreground activity
(active window app+title via the GNOME extension, active browser tab URL+title
via the Chrome bridge) every SAMPLE_INTERVAL seconds and writes it to a local
SQLite log. When the *context* changes (a new app or website) — and at most
once per JUDGE_COOLDOWN — it asks a cloud model whether the current activity is
on-task for the declared goal. Sustained off-task time past DRIFT_NUDGE_SECONDS
triggers a nudge (the overlay pops up), throttled by NUDGE_COOLDOWN and any
active snooze.

Cost control: judging is the only cloud call, and it fires only on context
change behind a cooldown — not every tick — so staying on one site costs one
judgment, not dozens. All activity stays local (SQLite); only titles/URLs sent
for a judgment leave the machine.

Storage stays flat as history grows: samples live in SQLite (indexed by ts),
never held in memory; reports aggregate with SQL.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from gi.repository import GLib

from . import browser, llm, windows

DB_PATH = Path.home() / ".local" / "share" / "ai-spotlight" / "activity.db"

SAMPLE_INTERVAL = 5       # TEMP(test): was 25
JUDGE_COOLDOWN = 5        # TEMP(test): was 60
DRIFT_NUDGE_SECONDS = 10  # TEMP(test): was 150
NUDGE_COOLDOWN = 30       # TEMP(test): was 600
DEFAULT_SNOOZE = 600      # a snooze lasts 10 min

_BROWSER_HINTS = ("chrome", "chromium", "brave", "edge", "firefox", "vivaldi", "opera")

JUDGE_SYS = (
    "You are a focus guardian. The user declared a work goal. Given their "
    "current computer activity, decide if it is on-task for that goal or a "
    "distraction. Treat entertainment/social/unrelated browsing as off-task "
    "unless it plausibly serves the goal. Respond with ONLY a JSON object: "
    '{"on_task": true|false, "activity": "<2-4 word label>", "reason": "<one short sentence>"}'
)

# Ambient mode: no single declared goal — measure against the user's plan for
# the day. Be lenient (this watches all day), flagging only clear procrastination.
AMBIENT_JUDGE_SYS = (
    "You are the user's gentle focus guardian, watching their computer activity "
    "throughout the day. They have NOT declared a single goal; instead judge "
    "against their task list for today. Decide whether the current activity is "
    "plausibly productive (working on a task, learning, admin, a reasonable "
    "break) or clear procrastination (entertainment, social media, aimless "
    "browsing unrelated to their tasks). Be lenient — only flag obvious "
    "distraction, never normal work or short breaks. Respond with ONLY a JSON "
    'object: {"on_task": true|false, "activity": "<2-4 word label>", '
    '"reason": "<one short sentence>"}'
)

# The assistant's own surfaces are never a distraction.
_SELF_HINTS = ("aispotlight", "ai-spotlight", "ai_spotlight", "dev.martin.aispotlight")


def _host(url: str) -> str:
    if "://" not in url:
        return ""
    try:
        return url.split("/")[2].lower()
    except IndexError:
        return ""


class FocusGuardian:
    def __init__(self, nudge_fn, task_titles_fn=None):
        # nudge_fn(info: dict) is called on the GTK main thread when the user
        # has drifted off task. info = {activity, reason, goal, minutes}.
        # task_titles_fn() optionally returns today's task titles so judgments
        # consider the user's actual plan, not just the declared goal.
        self._nudge = nudge_fn
        self._task_titles_fn = task_titles_fn
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self._init_db()

        self._goal: str | None = None
        self._session_id: int | None = None
        self._ambient = False          # always-on watching against today's tasks
        self._timer_id: int | None = None
        self._sampling = False

        self._last_key: str | None = None
        self._last_judge_ts = 0.0
        self._off_task_since: float | None = None
        self._last_offtask_info: dict | None = None
        self._last_nudge_ts = 0.0
        self._snooze_until = 0.0

        self._restore_session()

    # ---- db ----------------------------------------------------------------
    def _init_db(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal TEXT NOT NULL,
                    started REAL NOT NULL,
                    ended REAL
                );
                CREATE TABLE IF NOT EXISTS samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER,
                    ts REAL NOT NULL,
                    app TEXT, title TEXT, url TEXT, host TEXT
                );
                CREATE TABLE IF NOT EXISTS judgments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER,
                    ts REAL NOT NULL,
                    on_task INTEGER, activity TEXT, reason TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts);
                """
            )
            self._db.commit()

    def _restore_session(self):
        with self._lock:
            row = self._db.execute(
                "SELECT id, goal FROM sessions WHERE ended IS NULL ORDER BY started DESC LIMIT 1"
            ).fetchone()
        if row:
            self._session_id, self._goal = row[0], row[1]
            self._start_timer()

    # ---- session control ---------------------------------------------------
    def start_focus(self, goal: str):
        goal = goal.strip()
        if not goal:
            return
        self.stop_focus()
        now = time.time()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO sessions(goal, started) VALUES (?, ?)", (goal, now)
            )
            self._db.commit()
            self._session_id = cur.lastrowid
        self._goal = goal
        self._last_key = None
        self._off_task_since = None
        self._last_offtask_info = None
        self._snooze_until = 0.0
        self._start_timer()

    def stop_focus(self):
        if self._session_id is not None:
            with self._lock:
                self._db.execute(
                    "UPDATE sessions SET ended=? WHERE id=?", (time.time(), self._session_id)
                )
                self._db.commit()
        self._goal = None
        self._session_id = None
        self._off_task_since = None
        self._last_offtask_info = None
        # Fall back to ambient watching if it's enabled; only fully stop the
        # timer when nothing is watching.
        if not self._ambient:
            self._stop_timer()
        else:
            self._last_key = None

    # ---- ambient (always-on) watching --------------------------------------
    def start_ambient(self):
        """Watch continuously against today's tasks, with no declared goal.
        An explicit focus session (if any) takes precedence over ambient."""
        self._ambient = True
        self._last_key = None
        self._off_task_since = None
        self._snooze_until = 0.0
        self._start_timer()

    def stop_ambient(self):
        self._ambient = False
        self._off_task_since = None
        self._last_offtask_info = None
        if self._goal is None:
            self._stop_timer()

    def is_watching(self) -> bool:
        return self._goal is not None or self._ambient

    def snooze(self, seconds: int = DEFAULT_SNOOZE):
        self._snooze_until = time.time() + seconds
        self._off_task_since = None  # reset accumulation

    def is_active(self) -> bool:
        return self._goal is not None

    def status(self) -> dict:
        if not self.is_active():
            return {"active": False}
        with self._lock:
            row = self._db.execute(
                "SELECT started FROM sessions WHERE id=?", (self._session_id,)
            ).fetchone()
        started = row[0] if row else time.time()
        return {
            "active": True,
            "goal": self._goal,
            "minutes": int((time.time() - started) / 60),
            "snoozed": self._snooze_until > time.time(),
        }

    # ---- timer / sampling ---------------------------------------------------
    def _start_timer(self):
        if self._timer_id is None:
            self._timer_id = GLib.timeout_add_seconds(SAMPLE_INTERVAL, self._tick)

    def _stop_timer(self):
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None

    def _tick(self) -> bool:
        if self.is_watching() and not self._sampling:
            self._sampling = True
            threading.Thread(target=self._sample_and_process, daemon=True).start()
        return self.is_watching()  # stop the timer once nothing is watching

    def _collect(self) -> dict:
        """Blocking: read foreground window + active browser tab. Off-thread."""
        app = title = url = ""
        try:
            for w in windows.list_windows():
                if w.get("focus"):
                    app = w.get("app_name") or w.get("wm_class") or ""
                    title = w.get("title") or ""
                    break
        except Exception:
            pass
        is_browser = any(h in (app or "").lower() for h in _BROWSER_HINTS)
        # If we can't see the focused app (extension not active), still try the
        # browser tab as a best-effort — distractions are usually web pages.
        if is_browser or not app:
            try:
                tab = browser.get_active_tab()
                if tab:
                    url = tab.get("url", "")
                    if not title:
                        title = tab.get("title", "")
                    if not app:
                        app = "Browser"
            except Exception:
                pass
        return {"ts": time.time(), "app": app, "title": title, "url": url, "host": _host(url)}

    def _sample_and_process(self):
        sample = self._collect()
        GLib.idle_add(self._on_sample, sample)

    def _on_sample(self, sample: dict):
        self._sampling = False
        if not self.is_watching():
            return False
        with self._lock:
            self._db.execute(
                "INSERT INTO samples(session_id, ts, app, title, url, host) VALUES (?,?,?,?,?,?)",
                (self._session_id, sample["ts"], sample["app"], sample["title"],
                 sample["url"], sample["host"]),
            )
            self._db.commit()

        now = sample["ts"]
        if self._snooze_until > now:
            return False

        # Interacting with the assistant itself is never a distraction.
        if any(h in (sample["app"] or "").lower() for h in _SELF_HINTS):
            return False

        key = sample["host"] or sample["app"]
        if key and key != self._last_key and (now - self._last_judge_ts) >= JUDGE_COOLDOWN:
            self._last_key = key
            self._last_judge_ts = now
            threading.Thread(target=self._judge, args=(sample,), daemon=True).start()

        if (self._off_task_since
                and (now - self._off_task_since) >= DRIFT_NUDGE_SECONDS
                and (now - self._last_nudge_ts) >= NUDGE_COOLDOWN):
            self._last_nudge_ts = now
            info = dict(self._last_offtask_info or {})
            info["minutes"] = max(1, int((now - self._off_task_since) / 60))
            self._nudge(info)
        return False

    # ---- judging ------------------------------------------------------------
    def _judge(self, sample: dict):
        where = sample["host"] or sample["app"] or "unknown"
        titles = []
        if self._task_titles_fn:
            try:
                titles = self._task_titles_fn() or []
            except Exception:
                titles = []
        tasks_line = ""
        if titles:
            tasks_line = "TODAY'S TASKS:\n" + "\n".join(f"  - {t}" for t in titles[:8]) + "\n\n"

        ambient = self._goal is None
        # Ambient with nothing planned: no yardstick, so don't judge or nag.
        if ambient and not titles:
            return
        system = AMBIENT_JUDGE_SYS if ambient else JUDGE_SYS
        goal_line = "" if ambient else f"GOAL: {self._goal}\n\n"
        question = ("Is this plausibly productive toward today's tasks, or clear "
                    "procrastination?" if ambient else
                    "Is this on-task for the goal or today's tasks?")
        prompt = (
            f"{goal_line}{tasks_line}"
            f"CURRENT ACTIVITY:\n  app: {sample['app']}\n  window: {sample['title']}\n"
            f"  url: {sample['url']}\n  site: {where}\n\n"
            f"{question}"
        )
        raw = llm.oneshot(prompt, system=system, fast=True, timeout=20)
        verdict = self._parse(raw)
        if verdict is not None:
            GLib.idle_add(self._apply_judgment, verdict, sample)

    @staticmethod
    def _parse(raw: str) -> dict | None:
        if not raw:
            return None
        try:
            s = raw[raw.index("{"): raw.rindex("}") + 1]
            obj = json.loads(s)
            return {
                "on_task": bool(obj.get("on_task")),
                "activity": str(obj.get("activity", "")).strip(),
                "reason": str(obj.get("reason", "")).strip(),
            }
        except (ValueError, json.JSONDecodeError):
            return None

    def _apply_judgment(self, verdict: dict, sample: dict):
        with self._lock:
            self._db.execute(
                "INSERT INTO judgments(session_id, ts, on_task, activity, reason) VALUES (?,?,?,?,?)",
                (self._session_id, sample["ts"], int(verdict["on_task"]),
                 verdict["activity"], verdict["reason"]),
            )
            self._db.commit()
        if verdict["on_task"]:
            self._off_task_since = None
            self._last_offtask_info = None
        else:
            if self._off_task_since is None:
                self._off_task_since = time.time()
            tasks = []
            if self._task_titles_fn:
                try:
                    tasks = self._task_titles_fn() or []
                except Exception:
                    tasks = []
            self._last_offtask_info = {
                "activity": verdict["activity"] or (sample["host"] or sample["app"]),
                "reason": verdict["reason"],
                "goal": self._goal,
                "ambient": self._goal is None,
                "tasks": tasks[:4],
            }
        return False

    # ---- reports ------------------------------------------------------------
    def report_async(self, hours: float, on_done):
        threading.Thread(
            target=lambda: on_done(self._report(hours)), daemon=True
        ).start()

    def _report(self, hours: float) -> str:
        since = time.time() - hours * 3600
        with self._lock:
            rows = self._db.execute(
                "SELECT host, app, COUNT(*) FROM samples WHERE ts>=? "
                "GROUP BY host, app ORDER BY COUNT(*) DESC LIMIT 25",
                (since,),
            ).fetchall()
            offs = self._db.execute(
                "SELECT activity, reason, ts FROM judgments WHERE ts>=? AND on_task=0 "
                "ORDER BY ts DESC LIMIT 15",
                (since,),
            ).fetchall()
            goals = self._db.execute(
                "SELECT DISTINCT goal FROM sessions WHERE started>=? OR ended IS NULL",
                (since,),
            ).fetchall()
        if not rows:
            return "No activity logged in that period. Start a focus session with `focus <goal>`."

        lines = []
        for host, app, n in rows:
            mins = round(n * SAMPLE_INTERVAL / 60, 1)
            label = host or app or "unknown"
            lines.append(f"  {label}: ~{mins} min")
        off_lines = [f"  {a or '?'} — {r}" for a, r, _ in offs] or ["  (none flagged)"]
        goal_list = ", ".join(g[0] for g in goals) or "(none declared)"

        prompt = (
            f"Goal(s) this period: {goal_list}\n\n"
            f"Time by site/app (approx):\n" + "\n".join(lines) + "\n\n"
            f"Activities flagged off-task:\n" + "\n".join(off_lines) + "\n\n"
            "Write a brief, friendly focus report in Markdown: where the time went, "
            "roughly how much was on- vs off-task, and 1-2 concrete, gentle suggestions. "
            "Be concise."
        )
        narrative = llm.oneshot(prompt, fast=False, timeout=60)
        return narrative or ("**Activity summary**\n\n" + "\n".join(lines))
