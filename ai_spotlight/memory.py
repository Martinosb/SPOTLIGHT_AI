"""Memory Core — a durable, structured model of the user.

The keystone of the "knows me" vision. Stores atomic facts about the user
(name, courses, goals, projects, people, preferences, beliefs, health context)
captured two ways:

  * explicitly — the user says "remember ..." or edits the Memory tab,
  * automatically — after chats, a LOCAL model extracts durable facts from what
    the user said (private + free; personal facts never go to the cloud just to
    be learned).

Every chat then silently recalls the relevant memories into the model's context
so answers are personalized from the first turn. Whether the recall block is
shared with *cloud* models is governed by a single switch (pragmatic-hybrid:
default on, fully visible and reversible in the Memory tab).

Single module-level store (SQLite, in the shared activity.db) so the chat
backends, the overlay, and the dashboard all read/write the same memory.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from . import config

DB_PATH = Path.home() / ".local" / "share" / "ai-spotlight" / "activity.db"

CATEGORIES = ["identity", "academics", "goals", "projects", "people",
              "preferences", "health", "faith", "note"]
MAX_RECALL = 40
RECALL_CHAR_BUDGET = 2200
_MIN_EXTRACT_LEN = 16

EXTRACT_SYS = (
    "You extract durable, long-term facts about the USER from their message. "
    "Return ONLY a JSON array (which may be empty) of objects "
    '{"category": <one of: identity, academics, goals, projects, people, '
    'preferences, health, faith, note>, "content": "<concise third-person fact>"}. '
    "Include ONLY lasting facts worth remembering for months: their name, "
    "school/courses/program, goals, ongoing projects, important people, stable "
    "preferences, beliefs/faith, health context. Only facts the user EXPLICITLY "
    "stated — never infer, guess, or include anything marked implied/assumed. "
    "Do NOT include questions, one-off task chatter, or anything not about the "
    "user. If nothing qualifies, return []. No prose, JSON only."
)


class MemoryStore:
    def __init__(self):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self._init_db()

    def _init_db(self):
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category TEXT NOT NULL DEFAULT 'note',
                    content TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'user',   -- 'user' | 'auto'
                    confidence REAL NOT NULL DEFAULT 0.8,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL,
                    updated REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_mem_updated ON memories(updated);
                """
            )
            self._db.commit()

    # ---- privacy switch ----------------------------------------------------
    @staticmethod
    def allow_cloud() -> bool:
        return bool(config.load_state().get("memory_cloud", True))

    @staticmethod
    def set_allow_cloud(value: bool):
        config.save_state({"memory_cloud": bool(value)})

    # ---- CRUD --------------------------------------------------------------
    def add(self, content: str, category: str = "note",
            source: str = "user", confidence: float = 0.8) -> dict | None:
        content = " ".join((content or "").split()).strip()
        if not content:
            return None
        if category not in CATEGORIES:
            category = "note"
        norm = content.lower()
        now = time.time()
        with self._lock:
            row = self._db.execute(
                "SELECT id, source FROM memories WHERE lower(content)=?", (norm,)
            ).fetchone()
            if row:
                # Already known — just refresh recency, and promote auto→user.
                src = "user" if source == "user" else row[1]
                self._db.execute(
                    "UPDATE memories SET updated=?, source=? WHERE id=?", (now, src, row[0]))
                self._db.commit()
                return None
            cur = self._db.execute(
                "INSERT INTO memories(category,content,source,confidence,created,updated) "
                "VALUES (?,?,?,?,?,?)",
                (category, content, source, confidence, now, now),
            )
            self._db.commit()
            return {"id": cur.lastrowid, "category": category, "content": content}

    def update(self, mem_id: int, content=None, category=None, pinned=None):
        sets, args = [], []
        if content is not None:
            sets.append("content=?"); args.append(" ".join(content.split()))
        if category is not None and category in CATEGORIES:
            sets.append("category=?"); args.append(category)
        if pinned is not None:
            sets.append("pinned=?"); args.append(int(bool(pinned)))
        if not sets:
            return
        sets.append("updated=?"); args.append(time.time())
        args.append(mem_id)
        with self._lock:
            self._db.execute(f"UPDATE memories SET {', '.join(sets)} WHERE id=?", args)
            self._db.commit()

    def delete(self, mem_id: int):
        with self._lock:
            self._db.execute("DELETE FROM memories WHERE id=?", (mem_id,))
            self._db.commit()

    def forget_all(self):
        with self._lock:
            self._db.execute("DELETE FROM memories")
            self._db.commit()

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM memories").fetchone()[0]

    def list_grouped(self) -> dict:
        with self._lock:
            rows = self._db.execute(
                "SELECT id,category,content,source,pinned,updated FROM memories "
                "ORDER BY pinned DESC, updated DESC"
            ).fetchall()
        grouped: dict[str, list] = {}
        for mid, cat, content, source, pinned, updated in rows:
            grouped.setdefault(cat, []).append({
                "id": mid, "category": cat, "content": content,
                "source": source, "pinned": pinned, "updated": updated})
        return grouped

    # ---- recall ------------------------------------------------------------
    def recall_preamble(self, for_cloud: bool) -> str:
        if for_cloud and not self.allow_cloud():
            return ""
        with self._lock:
            rows = self._db.execute(
                "SELECT content FROM memories ORDER BY pinned DESC, updated DESC LIMIT ?",
                (MAX_RECALL,),
            ).fetchall()
        if not rows:
            return ""
        lines = ["What you know about the user (use it to personalize your help; "
                 "do not recite this list unless asked):"]
        budget = RECALL_CHAR_BUDGET
        for (content,) in rows:
            line = f"- {content}"
            if budget - len(line) < 0:
                break
            lines.append(line)
            budget -= len(line)
        return "\n".join(lines)

    # ---- auto-extraction (local model) -------------------------------------
    def extract_async(self, text: str):
        if not text or len(text.strip()) < _MIN_EXTRACT_LEN:
            return
        threading.Thread(target=self._extract, args=(text,), daemon=True).start()

    def _extract(self, text: str):
        from . import llm
        raw = llm.oneshot_local(
            f"USER MESSAGE:\n{text}\n\nExtract durable facts as a JSON array.",
            system=EXTRACT_SYS, timeout=60,  # generous: first (cold) model load can be slow
        )
        if not raw:
            return
        try:
            arr = json.loads(raw[raw.index("["): raw.rindex("]") + 1])
        except (ValueError, json.JSONDecodeError):
            return
        for obj in arr:
            if isinstance(obj, dict) and obj.get("content"):
                self.add(str(obj["content"]), str(obj.get("category", "note")),
                         source="auto", confidence=0.6)


_store: MemoryStore | None = None


def get_store() -> MemoryStore:
    global _store
    if _store is None:
        _store = MemoryStore()
    return _store


# Convenience module-level delegates (used by the chat backends / router).
def recall_preamble(for_cloud: bool) -> str:
    try:
        return get_store().recall_preamble(for_cloud)
    except Exception:
        return ""


def extract_async(text: str):
    try:
        get_store().extract_async(text)
    except Exception:
        pass
