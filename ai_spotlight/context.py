"""Context assembler — gathers everything the model should know about the user
into one preamble injected at the start of a chat.

Today it merges the Memory Core (who you are) with Google context (your schedule
& inbox). Cloud sharing of context honors the same single switch as memory
(pragmatic-hybrid): local models always get the full picture; cloud models get
it only when the user has allowed it. This module is the seam where future
context streams (files, system state, browser history) will plug in.
"""

from __future__ import annotations

from . import config, google_ctx, memory


def identity_block() -> str:
    """Who the user is — name + the email addresses that belong to them. This
    stops the model from narrating the user's own (or their repos') mail as if a
    stranger sent it. Empty if no [identity] is configured."""
    ident = config.user_identity()
    if not ident:
        return ""
    name = ident.get("name", "")
    emails = ident.get("emails") or []
    primary = ident.get("primary_email", "")
    lines = ["Who the user is:"]
    if name:
        lines.append(f"- Name: {name}")
    if emails:
        lines.append("- The user's own email addresses: " + ", ".join(emails) + ".")
    if primary:
        lines.append(f"- Primary/personal address: {primary}.")
    lines.append(
        "- Any mail from, to, or about these addresses is the user's own. Never "
        "describe the user's own sent or automated mail (e.g. GitHub "
        "notifications from their repositories) as coming from a different person."
    )
    return "\n".join(lines)


def chat_preamble(for_cloud: bool) -> str:
    parts: list[str] = []

    try:
        if (not for_cloud) or memory.MemoryStore.allow_cloud():
            i = identity_block()
            if i:
                parts.append(i)
    except Exception:
        pass

    try:
        m = memory.recall_preamble(for_cloud)  # already cloud-gated internally
        if m:
            parts.append(m)
    except Exception:
        pass

    try:
        if (not for_cloud) or memory.MemoryStore.allow_cloud():
            g = google_ctx.context_block()
            if g:
                parts.append(g)
    except Exception:
        pass

    return "\n\n".join(parts)
