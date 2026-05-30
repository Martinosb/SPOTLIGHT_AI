# AI Spotlight — Vision & Roadmap

> A local-first personal AI that **knows you and your machine**, watches your
> day, and proactively helps you excel — privately, on your terms.

This is a living plan. Nothing here is built until we agree on it. Edit it,
strike things out, reorder it — it's yours.

---

## The North Star

Most "AI assistants" are amnesiac chatbots in a box: every conversation starts
from zero, they know nothing about you, and they only ever *react*. The leap
we're going for is the opposite of all three:

1. **Memory** — it remembers who you are, what you're working on, and what it
   learned about you yesterday.
2. **Context** — it can see (with your permission) what's on your screen, your
   calendar, your files, your habits — so its help is *specific to your life*.
3. **Initiative** — it doesn't wait to be asked. It surfaces the right thing at
   the right moment.

The combination is what makes it feel futuristic. Each one alone is a toy;
together they're a second brain that lives on your machine.

---

## Design principles (non-negotiable)

- **Local-first.** Your context lives on *your* disk. Cloud models are used
  only for reasoning you opt into, and you can see/limit exactly what leaves.
- **Private models for private data.** You have `nomic-embed` + Gemma/Qwen
  locally — sensitive context (files, activity, profile) is processed locally
  by default; cloud is for hard reasoning you choose.
- **Transparent & reversible.** A "what do you know about me" view you can read,
  edit, and wipe. Nothing about you is a black box.
- **You hold the wheel.** Pause anytime, exclude apps/sites, and every action
  it takes on your machine is logged and (for anything destructive) confirmed.
- **Earn trust incrementally.** Build one layer, live with it, tune it, then add
  the next. No big-bang.

---

## Architecture — five layers + a spine

```
                 ┌─────────────────────────────────────────┐
   INTERFACE     │  overlay · dashboard · voice · proactive  │
                 ├─────────────────────────────────────────┤
   ACTION        │  automation · agentic mode · routines     │
                 ├─────────────────────────────────────────┤
   PROACTIVE     │  "anything helpful?" engine · briefings   │
                 ├─────────────────────────────────────────┤
   REASONING     │  context assembler · model router         │
                 ├─────────────────────────────────────────┤
   CONTEXT +     │  profile/memory · local knowledge (RAG) · │
   MEMORY        │  activity · calendar/email · machine state│
                 └─────────────────────────────────────────┘
   SPINE:  Privacy · Transparency · Control  (runs through every layer)
```

We already have pieces of the top and bottom: the overlay/dashboard (interface),
agentic mode (action), the focus guardian (a slice of activity + proactive), and
tasks/clipboard (early context). The plan fills in the **middle and the
foundation** — which is where the intelligence actually comes from.

---

## Roadmap

### ✅ Phase 0 — Foundation (done)
Overlay + dashboard, multi-model chat (Groq / Ollama / Claude / Antigravity) with
web search, clipboard manager, focus guardian, Tasks & Day with firm reminders.

### Phase 1 — The Memory Core  ·  *"know me"*  ← recommended first
The keystone. A durable, structured model of **you**:
- **Profile:** identity, courses this semester, goals, active projects, key
  people, preferences, values (incl. your FORGE/reading/faith goals).
- **Auto-memory:** facts the AI extracts from your conversations and activity
  ("Martin's OS project deadline is X", "prefers concise answers").
- **Recall:** every chat silently pulls the relevant memories into context, so
  answers are personalized from turn one.
- **Transparency view** in the dashboard: read / edit / delete everything it
  knows. One button to forget.

*Why first:* every other layer gets dramatically smarter once the assistant has
a persistent picture of you. Small to build, huge multiplier.

### Phase 2 — Local Knowledge / RAG  ·  *"know my stuff"*  ·  ⏭️ SKIPPED (2026-05-26)
*Deferred by Martin — can revisit later.*
Turn your files into an answerable knowledge base, all locally:
- Index lecture notes, PDFs, your own captured notes, and code using the local
  `nomic-embed` model → a local vector store.
- **"Chat with my courses/files"**, semantic search across everything you own.
- Quiz-yourself + spaced repetition for exams (the academics goal).
- This is your **second brain** — it answers "what did the lecturer say about X"
  from *your* materials, not the open web.

### Phase 3 — Context-Aware Reasoning  ·  *"use everything"*
The engine that makes help *specific*:
- **Context assembler:** on any request, gather profile + recent activity +
  relevant documents + calendar → feed the model the full picture.
- **Model router:** local model for private/quick/cheap, cloud for hard
  reasoning — automatically, by sensitivity and difficulty.
- **Write-back:** after useful exchanges, distill durable facts into memory.

### Phase 4 — Machine & Life Awareness  ·  *"know my world"*  ·  🚧 in progress
Plug in the remaining context streams (each individually toggleable):
- ✅ **Google Calendar + Gmail + Tasks** (read-only) — classes, deadlines,
  unread/important mail, to-do list. Folded into the context assembler.
- ✅ **Identity** — name + all the user's email addresses, so the model never
  mistakes the user's own/automated mail for a stranger's. (`[identity]` in config)
- 🔲 **System sensors** — battery, disk, network, uptime, focus-time today.
- 🔲 **Files & projects** — recent files, downloads, git repos you're active in.
- 🔲 **Browser history** — what you've been researching.

### Phase 5 — The Proactive Engine  ·  *"be proactive"*  ·  🚧 first cut live
The brain that watches the streams and speaks up — tuned to your **firm** style:
- ✅ **Morning briefing** & **evening review** (`proactive.py`): clock-driven,
  fires once/day (≥07:00 / ≥20:00), composes from tasks + habits + Calendar +
  Gmail + Google Tasks, written by a model (local when cloud sharing is off,
  with a deterministic fallback). Pull on demand with `brief` / `review`.
- ✅ **Ambient focus guardian** (`focus.py`): always-on from login (no declared
  goal), samples foreground app + browser tab every 25s, judges each context
  change against *today's tasks* (cloud fast model), and gently checks in when
  you drift into procrastination — "Martin, is YouTube truly what you want now?
  You've still got X, Y." Toggle with `watch on` / `watch off`; the assistant's
  own windows are never flagged. (Swap the judge to Claude Haiku by adding an
  Anthropic key.)
- 🔲 A periodic reasoner: *"given everything right now, is there one helpful
  thing to surface?"* (task overdue/due-soon nudges already cover part of this).
- 🔲 Context-triggered nudges: calendar gaps → "30 min free, work on X"; opened
  the same PDF 3× → "summarize it?"; 4h heads-down → "break?".
- 🔲 Habit/faith/health check-ins from your goals.

### Phase 6 — Action & Automation  ·  *"do things for me"*
Let it *act*, safely:
- **Natural-language routines:** "every morning open my class slides and summarize
  new emails", "when I start a focus session, silence notifications".
- Expand agentic mode (Claude Code) for multi-step computer tasks, behind the
  existing safety guard.
- Conversational voice mode for hands-free use.

---

## The Privacy & Control spine (built from Phase 1 onward)

- **Local by default; per-stream cloud opt-in.** A clear switchboard: which
  context (activity, files, calendar, mail) may ever be sent to a cloud model.
- **Encryption at rest** for the sensitive stores (profile, activity, clipboard).
- **Transparency:** the "what you know about me" view; an **action log** of
  everything the assistant did on your machine.
- **Kill switches:** global pause, per-app/site exclusions, incognito respected,
  confirmations for anything destructive or outward-facing.

---

## What we'd build vs. what we'd reuse

- **Reuse:** the daemon, overlay, dashboard, SQLite stores, multi-model router,
  focus guardian, agentic mode, Chrome/GNOME bridges, local embeddings.
- **New core pieces:** the memory store + recall, the local vector index, the
  context assembler, the proactive reasoner, the calendar/mail/system sensors,
  and the privacy switchboard + transparency UI.

---

## Decisions (2026-05-26)
1. **Start with the Memory Core.** ← building now
2. **Pragmatic hybrid privacy:** cloud models *may* use memory/context for
   sharper help, but behind a switch + a transparency view. Personal-fact
   *extraction* runs on the **local** model (private + free).
3. **Context scope (eventually): everything** — screen/app activity, files &
   projects, calendar & email, system/device state, and general activity.
4. **Voice:** nice later, not a priority now.
