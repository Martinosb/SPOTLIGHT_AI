"""Google context — read-only Calendar + Gmail + Tasks awareness.

Gives the assistant awareness of your schedule, important mail, and to-do list
so it can answer with that context and build proactive briefings. Strictly
READ-ONLY scopes — it can never send mail, delete, or modify anything.

Setup is one-time and user-driven (we can't create a Google Cloud OAuth client
for you):
  1. Console → create a project, enable Google Calendar API + Gmail API.
  2. Configure the OAuth consent screen (External; add yourself as a test user).
  3. Create an OAuth client ID of type "Desktop app", download the JSON.
  4. Save it as  ~/.config/ai-spotlight/google_client.json
  5. In the overlay, run  `google connect`  → a browser opens, you approve,
     and a token is stored at ~/.config/ai-spotlight/google_token.json.

Calendar and Gmail are independent: if your institution blocks Gmail's
restricted scope, Calendar still works.

Results are cached briefly so we never hammer the API on every keystroke.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "ai-spotlight"
CLIENT_JSON = CONFIG_DIR / "google_client.json"
TOKEN_JSON = CONFIG_DIR / "google_token.json"

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/tasks.readonly",
]

_CACHE_TTL = 300  # seconds
_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()
_services: dict[str, object] = {}


def configured() -> bool:
    return CLIENT_JSON.exists()


def authorized() -> bool:
    return TOKEN_JSON.exists()


def granted_scopes() -> list[str]:
    """Scopes the stored token actually carries (may be fewer than SCOPES if it
    was granted before a scope was added)."""
    if not TOKEN_JSON.exists():
        return []
    try:
        return json.loads(TOKEN_JSON.read_text()).get("scopes", []) or []
    except Exception:
        return []


def needs_reauth() -> bool:
    """True when connected but the stored token is missing a scope we now need
    (e.g. Google Tasks, added after the first connect). The user must re-run
    `google connect` to grant it — a token refresh can't widen scopes."""
    if not authorized():
        return False
    return not set(SCOPES).issubset(set(granted_scopes()))


def _creds():
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request

    if not TOKEN_JSON.exists():
        return None
    # Read scopes from the token itself rather than forcing SCOPES, so a token
    # that predates a newly-added scope still loads (the affected API just
    # returns empty until the user reconnects).
    creds = Credentials.from_authorized_user_file(str(TOKEN_JSON))
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_JSON.write_text(creds.to_json())
        except Exception:
            return None
    return creds if creds and creds.valid else None


def _service(name: str, version: str):
    key = f"{name}{version}"
    if key in _services:
        return _services[key]
    creds = _creds()
    if creds is None:
        return None
    from googleapiclient.discovery import build
    svc = build(name, version, credentials=creds, cache_discovery=False)
    _services[key] = svc
    return svc


def authorize() -> tuple[bool, str]:
    """Run the interactive OAuth flow (opens a browser). Blocking — call from a
    worker thread. Returns (ok, message)."""
    if not CLIENT_JSON.exists():
        return False, (f"No OAuth client found. Save your Google 'Desktop app' "
                       f"credentials JSON to {CLIENT_JSON}, then try again.")
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_JSON), SCOPES)
        creds = flow.run_local_server(port=0, prompt="consent",
                                      authorization_prompt_message="")
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        TOKEN_JSON.write_text(creds.to_json())
        _services.clear()
        _cache.clear()
        return True, "Connected to Google ✓ — Calendar & Gmail are now available."
    except Exception as e:
        return False, f"Couldn't connect: {e}"


def disconnect():
    try:
        TOKEN_JSON.unlink()
    except FileNotFoundError:
        pass
    _services.clear()
    _cache.clear()


def _cached(key: str, producer):
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL:
            return hit[1]
    val = producer()
    with _lock:
        _cache[key] = (now, val)
    return val


# ---- Calendar --------------------------------------------------------------
def _fetch_events(hours: float, max_results: int) -> list[dict]:
    svc = _service("calendar", "v3")
    if svc is None:
        return []
    now = datetime.now(timezone.utc)
    try:
        resp = svc.events().list(
            calendarId="primary",
            timeMin=now.isoformat(),
            timeMax=(now + timedelta(hours=hours)).isoformat(),
            singleEvents=True, orderBy="startTime", maxResults=max_results,
        ).execute()
    except Exception:
        return []
    out = []
    for ev in resp.get("items", []):
        start = ev.get("start", {})
        when = start.get("dateTime") or start.get("date") or ""
        out.append({
            "summary": ev.get("summary", "(no title)"),
            "start": when,
            "all_day": "date" in start and "dateTime" not in start,
            "location": ev.get("location", ""),
        })
    return out


def upcoming_events(hours: float = 24, max_results: int = 10) -> list[dict]:
    if not authorized():
        return []
    return _cached(f"events:{hours}:{max_results}",
                   lambda: _fetch_events(hours, max_results))


# ---- Gmail -----------------------------------------------------------------
def _fetch_mail(max_results: int) -> list[dict]:
    svc = _service("gmail", "v1")
    if svc is None:
        return []
    try:
        lst = svc.users().messages().list(
            userId="me", q="is:unread (is:important OR in:inbox)",
            maxResults=max_results,
        ).execute()
    except Exception:
        return []
    out = []
    for m in lst.get("messages", []):
        try:
            msg = svc.users().messages().get(
                userId="me", id=m["id"], format="metadata",
                metadataHeaders=["From", "Subject"],
            ).execute()
        except Exception:
            continue
        headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
        sender = headers.get("From", "")
        if "<" in sender:
            sender = sender.split("<")[0].strip().strip('"') or sender
        out.append({
            "from": sender,
            "subject": headers.get("Subject", "(no subject)"),
            "snippet": msg.get("snippet", "")[:140],
        })
    return out


def unread_mail(max_results: int = 8) -> list[dict]:
    if not authorized():
        return []
    return _cached(f"mail:{max_results}", lambda: _fetch_mail(max_results))


def _decode_part(part: dict) -> str:
    import base64
    data = (part.get("body") or {}).get("data") or ""
    if not data:
        return ""
    try:
        return base64.urlsafe_b64decode(data.encode("ascii")).decode("utf-8", "replace")
    except Exception:
        return ""


def _extract_body(payload: dict) -> str:
    """Walk a Gmail payload and return the best plain-text body we can find."""
    mime = payload.get("mimeType", "")
    if mime == "text/plain":
        return _decode_part(payload)
    if mime.startswith("multipart/"):
        # Prefer text/plain anywhere in the tree; fall back to html stripped.
        plain, html = "", ""
        stack = list(payload.get("parts") or [])
        while stack:
            p = stack.pop(0)
            pm = p.get("mimeType", "")
            if pm.startswith("multipart/"):
                stack.extend(p.get("parts") or [])
            elif pm == "text/plain" and not plain:
                plain = _decode_part(p)
            elif pm == "text/html" and not html:
                html = _decode_part(p)
        if plain:
            return plain
        if html:
            import re
            text = re.sub(r"<style[^>]*>.*?</style>", "", html, flags=re.S | re.I)
            text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.S | re.I)
            text = re.sub(r"<[^>]+>", " ", text)
            text = re.sub(r"\s+", " ", text)
            return text.strip()
    if mime == "text/html":
        import re
        html = _decode_part(payload)
        text = re.sub(r"<[^>]+>", " ", html)
        return re.sub(r"\s+", " ", text).strip()
    return ""


def _fetch_mail_full(max_results: int, body_chars: int) -> list[dict]:
    svc = _service("gmail", "v1")
    if svc is None:
        return []
    try:
        lst = svc.users().messages().list(
            userId="me", q="is:unread (is:important OR in:inbox) -category:promotions -category:social",
            maxResults=max_results,
        ).execute()
    except Exception:
        return []
    out = []
    for m in lst.get("messages", []):
        try:
            msg = svc.users().messages().get(
                userId="me", id=m["id"], format="full",
            ).execute()
        except Exception:
            continue
        payload = msg.get("payload", {}) or {}
        headers = {h["name"]: h["value"] for h in payload.get("headers", [])}
        sender = headers.get("From", "")
        if "<" in sender:
            sender = sender.split("<")[0].strip().strip('"') or sender
        body = _extract_body(payload)[:body_chars].strip()
        out.append({
            "from": sender,
            "subject": headers.get("Subject", "(no subject)"),
            "date": headers.get("Date", ""),
            "snippet": msg.get("snippet", "")[:200],
            "body": body,
            "labels": msg.get("labelIds", []) or [],
        })
    return out


def unread_mail_full(max_results: int = 12, body_chars: int = 1500) -> list[dict]:
    """Same selection as `unread_mail` but pulls the message body so the model
    can summarize and triage. Cached separately because it's heavier."""
    if not authorized():
        return []
    return _cached(f"mail_full:{max_results}:{body_chars}",
                   lambda: _fetch_mail_full(max_results, body_chars))


# ---- Tasks -----------------------------------------------------------------
def _fetch_tasks(max_results: int) -> list[dict]:
    svc = _service("tasks", "v1")
    if svc is None:
        return []
    try:
        lists = svc.tasklists().list(maxResults=20).execute().get("items", [])
    except Exception:
        return []
    out: list[dict] = []
    for tl in lists:
        try:
            resp = svc.tasks().list(
                tasklist=tl["id"], showCompleted=False, showHidden=False,
                maxResults=max_results,
            ).execute()
        except Exception:
            continue
        for t in resp.get("items", []):
            title = (t.get("title") or "").strip()
            if not title or t.get("status") == "completed":
                continue
            out.append({
                "title": title,
                "list": tl.get("title", ""),
                "due": t.get("due", ""),          # RFC3339 date (midnight UTC)
                "notes": (t.get("notes") or "").strip()[:120],
            })
    # Dated tasks first (earliest due), then undated.
    out.sort(key=lambda x: (x["due"] == "", x["due"]))
    return out[:max_results]


def pending_tasks(max_results: int = 12) -> list[dict]:
    if not authorized():
        return []
    return _cached(f"gtasks:{max_results}", lambda: _fetch_tasks(max_results))


# ---- formatting / context --------------------------------------------------
def fmt_event_time(iso: str, all_day: bool) -> str:
    if not iso:
        return ""
    try:
        if all_day:
            d = datetime.fromisoformat(iso)
            return d.strftime("%a %-d %b · all day")
        d = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()
        today = datetime.now().astimezone().date()
        prefix = "" if d.date() == today else d.strftime("%a ")
        return prefix + d.strftime("%-I:%M %p").lower()
    except ValueError:
        return iso


def fmt_task_due(iso: str) -> str:
    if not iso:
        return ""
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return d.strftime("%a %-d %b")
    except ValueError:
        return ""


def context_block() -> str:
    """A compact 'your schedule, tasks & mail' block for the model's context.
    Empty if not connected. Uses cached data."""
    if not authorized():
        return ""
    lines = []
    evs = upcoming_events(hours=24, max_results=6)
    if evs:
        lines.append("Upcoming events (next 24h):")
        for e in evs:
            loc = f" @ {e['location']}" if e["location"] else ""
            lines.append(f"- {fmt_event_time(e['start'], e['all_day'])}: {e['summary']}{loc}")
    gtasks = pending_tasks(max_results=10)
    if gtasks:
        lines.append("Google Tasks (to-do, not yet done):")
        for t in gtasks:
            due = fmt_task_due(t["due"])
            suffix = f" (due {due})" if due else ""
            lines.append(f"- {t['title']}{suffix}")
    mail = unread_mail(max_results=5)
    if mail:
        lines.append("Unread/important mail:")
        for m in mail:
            lines.append(f"- {m['from']}: {m['subject']}")
    if not lines:
        return ""
    return "The user's schedule, tasks & inbox right now:\n" + "\n".join(lines)
