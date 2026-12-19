"""actions/crm.py — personal CRM tool for the model.

Local contacts, interaction logs and follow-ups live in `memory/crm.json`.
The tool is the model-facing door for `core/crm.py`; everything stays on this
machine and never raises. Destructive actions (remove) confirm the removed
record so a wrong match is visible.
"""
from __future__ import annotations

from core import outcome
from core import crm as crm_core

_ALIASES = {
    "contacts": "list", "all": "list", "recent": "list",
    "search": "find", "lookup": "find", "query": "find",
    "show": "get", "open": "get", "view": "get", "info": "get",
    "contact": "get", "lookup_contact": "get",
    "create": "add", "new": "add", "remember": "add",
    "edit": "update", "set": "update", "change": "update",
    "delete": "remove", "forget": "remove", "del": "remove",
    "log_interaction": "log", "interaction": "log", "note": "log",
    "followup": "follow_up", "follow-up": "follow_up", "remind": "follow_up",
    "due_follow_ups": "due", "followups": "due", "follow-ups": "due",
    "upcoming": "due", "stats": "status", "summary": "status",
    "help": "help", "?": "help",
}

_ACTIONS = ("status", "list", "find", "get", "add", "update", "remove",
            "log", "follow_up", "due", "stats", "help")

_FIELD_KEYS = ("name", "emails", "phones", "company", "role", "tags",
               "notes", "follow_up", "follow_up_note")

HELP_TEXT = (
    "Personal CRM (local only)\n\n"
    "status — contact, interaction and follow-up counts\n"
    "list — saved contacts (limit)\n"
    "find — search names, emails, company, tags, notes (query, limit)\n"
    "get — one contact with recent interactions (contact)\n"
    "add — create a contact (name, emails, phones, company, role, tags, "
    "notes, follow_up, follow_up_note)\n"
    "update — change fields on a contact (contact, plus fields to change)\n"
    "remove — delete a contact (contact)\n"
    "log — add an interaction note (contact, summary, kind: email/call/"
    "meeting/message/note/other)\n"
    "follow_up — set or clear a follow-up date (contact, when YYYY-MM-DD or "
    "today/tomorrow/yesterday/empty, note)\n"
    "due — follow-ups due today or earlier\n"
    "stats — same counts as status\n\n"
    "Everything is stored locally in memory/crm.json. Emails, phones and tags "
    "accept a comma-separated string or a list. Contact ids, names or emails "
    "all identify a contact. Use action=help to show this list."
)


def _ref(p: dict, *, fallback_name: bool = True) -> str:
    for key in ("contact", "contact_id", "id", "ref", "email"):
        value = p.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    if fallback_name:
        value = p.get("name")
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _field_kwargs(p: dict) -> dict:
    out = {}
    for key in _FIELD_KEYS:
        if key in p and p[key] is not None:
            out[key] = p[key]
    return out


def _confirm(contact: dict) -> str:
    name = contact.get("name") or "(contact)"
    cid = contact.get("id") or ""
    bits = [f"{name} [id: {cid}]"]
    if contact.get("follow_up"):
        bits.append(f"follow-up {contact['follow_up']}")
    return "; ".join(bits)


def _status_text() -> str:
    s = crm_core.stats()
    return (f"CRM: {s['contacts']} contact"
            f"{'s' if s['contacts'] != 1 else ''}, "
            f"{s['interactions']} interaction"
            f"{'s' if s['interactions'] != 1 else ''}, "
            f"{s['with_follow_up']} follow-up"
            f"{'s' if s['with_follow_up'] != 1 else ''} scheduled, "
            f"{s['due']} due now. Stored locally in memory/crm.json.")


def _list(p: dict) -> str:
    rows = crm_core.list_contacts(limit=p.get("limit"))
    if not rows:
        return "No contacts saved yet."
    lines = [f"{len(rows)} contact(s):"]
    lines += [crm_core.format_contact_line(c) for c in rows]
    return "\n".join(lines)


def _find(p: dict) -> str:
    query = " ".join(str(p.get("query") or p.get("q") or "").split())[:120]
    if not query:
        return outcome.failed("crm", "Tell me what to search for (query).")
    rows = crm_core.find_contacts(query, limit=p.get("limit"))
    if not rows:
        return f"No contacts match '{query[:80]}'."
    lines = [f"{len(rows)} contact(s) matching '{query[:80]}':"]
    lines += [crm_core.format_contact_line(c) for c in rows]
    return "\n".join(lines)


def _get(p: dict) -> str:
    ref = _ref(p)
    if not ref:
        return outcome.failed(
            "crm", "Which contact? Pass contact as an id, name or email.")
    contact = crm_core.get_contact(ref)
    if contact is None:
        return outcome.failed("crm", f"no contact found for '{ref[:80]}'")
    return crm_core.format_contact(contact)


def _add(p: dict) -> str:
    fields = _field_kwargs(p)
    name = str(fields.pop("name", "") or "")
    contact = crm_core.add_contact(name=name, **fields)
    return f"Added contact {_confirm(contact)}."


def _update(p: dict) -> str:
    ref = _ref(p, fallback_name=False)
    if not ref:
        # Allow {"contact_id": ...}; otherwise "name" cannot be both the
        # record being looked up and its new value, so ask for an explicit id.
        return outcome.failed(
            "crm",
            "Which contact should I update? Pass contact as an id, name or "
            "email (the name field is the new name).")
    changes = _field_kwargs(p)
    if not changes:
        return outcome.failed(
            "crm",
            "Nothing to change: pass company, role, emails, phones, tags, "
            "notes, follow_up or name.")
    contact = crm_core.update_contact(ref, **changes)
    return f"Updated contact {_confirm(contact)}."


def _remove(p: dict) -> str:
    ref = _ref(p)
    if not ref:
        return outcome.failed(
            "crm", "Which contact should I remove? Pass contact as an id, "
                   "name or email.")
    removed = crm_core.remove_contact(ref)
    return (f"Removed contact {removed.get('name') or '(contact)'} "
            f"[id: {removed.get('id') or ''}].")


def _log(p: dict) -> str:
    ref = _ref(p)
    if not ref:
        return outcome.failed(
            "crm", "Which contact? Pass contact as an id, name or email.")
    summary = p.get("summary") or p.get("text") or p.get("note") or ""
    if not str(summary).strip():
        return outcome.failed(
            "crm", "What happened? Pass a short summary to log.")
    kind = str(p.get("kind") or "note").strip().lower()
    contact = crm_core.log_interaction(ref, summary, kind=kind)
    kind_clean = (contact.get("interactions") or [{}])[-1].get("kind") or kind
    return (f"Logged {kind_clean} for {contact.get('name') or ref} "
            f"[id: {contact.get('id') or ''}].")


def _follow_up(p: dict) -> str:
    ref = _ref(p)
    if not ref:
        return outcome.failed(
            "crm", "Which contact? Pass contact as an id, name or email.")
    if "when" in p:
        when = p.get("when")
    elif "date" in p:
        when = p.get("date")
    elif "follow_up" in p:
        when = p.get("follow_up")
    else:
        return outcome.failed(
            "crm", "When should I follow up? Pass when as YYYY-MM-DD (or "
                   "today/tomorrow/yesterday, or empty to clear).")
    note_provided = ("note" in p or "follow_up_note" in p)
    note = p.get("note") if "note" in p else p.get("follow_up_note")
    if note_provided:
        contact = crm_core.set_follow_up(ref, when, note=note)
    else:
        contact = crm_core.set_follow_up(ref, when)
    if contact.get("follow_up"):
        line = (f"Follow-up for {contact.get('name') or ref} set to "
                f"{contact['follow_up']}")
        if contact.get("follow_up_note"):
            line += f" - {contact['follow_up_note']}"
        return line + "."
    return f"Cleared follow-up for {contact.get('name') or ref}."


def _due(p: dict) -> str:
    rows = crm_core.due_follow_ups()
    if not rows:
        return "No follow-ups are due right now."
    lines = [f"{len(rows)} follow-up(s) due:"]
    lines += ["- " + crm_core.format_followup(r) for r in rows[:crm_core.MAX_LIST]]
    return "\n".join(lines)


def crm(parameters: dict, player=None) -> str:
    """Local personal CRM: contacts, interactions and follow-ups. Never raises."""
    try:
        p = parameters if isinstance(parameters, dict) else {}
        raw = str(p.get("action") or "status").strip().lower()
        action = _ALIASES.get(raw, raw)
        if action not in _ACTIONS:
            return outcome.failed(
                "crm",
                f"unknown action '{raw[:24]}' — use status, list, find, get, "
                "add, update, remove, log, follow_up or due")
        if action == "help":
            return HELP_TEXT
        if action in ("status", "stats"):
            return _status_text()
        if action == "list":
            return _list(p)
        if action == "find":
            return _find(p)
        if action == "get":
            return _get(p)
        if action == "add":
            return _add(p)
        if action == "update":
            return _update(p)
        if action == "remove":
            return _remove(p)
        if action == "log":
            return _log(p)
        if action == "follow_up":
            return _follow_up(p)
        return _due(p)
    except crm_core.CRMError as e:
        return outcome.failed("crm", str(e))
    except Exception as e:
        return outcome.failed("crm", f"{type(e).__name__}: {e}")


TOOL = {
    "name": "crm",
    "description": (
        "Local personal CRM for people the user knows: contacts with emails, "
        "phones, company, role, tags, notes, a list of interactions and an "
        "optional next follow-up date. Use action=list to show contacts, find "
        "to search, get for one contact with recent interactions, add to "
        "create a contact, update to edit fields, remove to delete a contact, "
        "log to append an interaction (email, call, meeting, message, note, "
        "other), follow_up to set/clear a follow-up date (YYYY-MM-DD or "
        "today/tomorrow/yesterday), due for due follow-ups, or status for "
        "counts. Everything is stored locally in memory/crm.json and nothing "
        "is sent anywhere. Use the contact id, name or email to identify a "
        "contact; for update pass action=contact or id. Never invent contact "
        "details — ask if unsure, and confirm any removal."
    ),
    "brief": (
        "Local personal CRM: contacts, interactions, notes and follow-up "
        "dates stored only in memory/crm.json."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "status, list, find, get, add, update, remove, log, "
                    "follow_up, due, stats or help."),
                "enum": list(_ACTIONS),
            },
            "contact": {
                "type": "STRING",
                "description": (
                    "Contact id, name or email for get, update, remove, log "
                    "and follow_up."),
            },
            "name": {
                "type": "STRING",
                "description": "Contact name for add, or new name for update.",
            },
            "emails": {
                "type": "STRING",
                "description": (
                    "Comma-separated email addresses (or a list) for add or "
                    "update; empty clears them."),
            },
            "phones": {
                "type": "STRING",
                "description": (
                    "Comma-separated phone numbers (or a list) for add or "
                    "update; empty clears them."),
            },
            "company": {
                "type": "STRING",
                "description": "Company for add or update.",
            },
            "role": {
                "type": "STRING",
                "description": "Job title or role for add or update.",
            },
            "tags": {
                "type": "STRING",
                "description": (
                    "Comma-separated tags (or a list) for add or update; "
                    "empty clears them."),
            },
            "notes": {
                "type": "STRING",
                "description": "Free-form notes for add or update.",
            },
            "follow_up": {
                "type": "STRING",
                "description": (
                    "Next follow-up date as YYYY-MM-DD (or today/tomorrow/"
                    "yesterday, or empty to clear) when adding or updating."),
            },
            "follow_up_note": {
                "type": "STRING",
                "description": "Short reason for the follow-up date.",
            },
            "query": {
                "type": "STRING",
                "description": "Search terms for find.",
            },
            "limit": {
                "type": "INTEGER",
                "description": "Maximum results for list or find (1-50).",
            },
            "summary": {
                "type": "STRING",
                "description": "Short interaction summary for log.",
            },
            "kind": {
                "type": "STRING",
                "description": (
                    "Interaction kind for log: email, call, meeting, "
                    "message, note or other."),
                "enum": list(crm_core.INTERACTION_KINDS),
            },
            "when": {
                "type": "STRING",
                "description": (
                    "Follow-up date for follow_up: YYYY-MM-DD or today/"
                    "tomorrow/yesterday, or empty to clear."),
            },
            "note": {
                "type": "STRING",
                "description": "Optional follow-up note for follow_up.",
            },
        },
        "required": ["action"],
    },
    "handler": crm,
}
