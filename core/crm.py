"""core/crm.py — personal CRM: contacts, interactions and follow-ups.

WHAT THIS IS
    A small local contact book for the people the user works and lives with:
    names, emails, phones, company/role, tags, free-form notes, a log of
    interactions and an optional next follow-up date. It lives on this machine
    at `memory/crm.json` (patched in tests) and is read/written atomically.

    The model reaches it through `actions/crm.py` (`crm` tool): list, find,
    get, add, update, remove, log, follow_up, due, stats and help. The morning
    briefing lists follow-ups that are due.

PRIVACY / AUDIT
    Nothing here touches the network. Audit entries record the contact id and
    the mutation kind only — never emails, phone numbers, notes or interaction
    summaries. Corrupt or malformed store files raise a typed CRMError instead
    of being silently overwritten.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

_BASE = Path(__file__).resolve().parent.parent
CRM_PATH = _BASE / "memory" / "crm.json"

MAX_NAME_CHARS = 120
MAX_COMPANY_CHARS = 120
MAX_ROLE_CHARS = 80
MAX_NOTES_CHARS = 2000
MAX_FOLLOWUP_NOTE_CHARS = 200
MAX_INTERACTION_CHARS = 500
MAX_EMAILS = 5
MAX_PHONES = 5
MAX_TAGS = 8
MAX_TAG_CHARS = 24
MAX_INTERACTIONS = 100
DEFAULT_LIST = 20
MAX_LIST = 50

INTERACTION_KINDS = ("email", "call", "meeting", "message", "note", "other")
_KIND_ALIASES = {
    "mail": "email", "e-mail": "email",
    "phone": "call", "telephone": "call", "voice": "call",
    "meet": "meeting", "meetup": "meeting",
    "chat": "message", "text": "message", "dm": "message", "whatsapp": "message",
    "memo": "note", "remark": "note",
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^[0-9+()\-.\s]{3,30}$")
_WS_RE = re.compile(r"\s+")
_LOCK = threading.RLock()


class CRMError(RuntimeError):
    """Safe-to-show CRM error (validation, not found, corrupt store)."""


def _clamp_int(value, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _clean(value, limit: int = 200) -> str:
    text = str(value or "").replace("\x00", "")
    text = _WS_RE.sub(" ", text).strip()
    return text[:max(1, int(limit))]


def _check_len(value, label: str, limit: int) -> str:
    text = str(value or "").replace("\x00", "")
    text = _WS_RE.sub(" ", text).strip()
    if len(text) > limit:
        raise CRMError(f"{label} is too long ({len(text)} chars; max {limit})")
    return text


def _now_iso(now: float | None = None) -> str:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _today(now: float | None = None) -> date:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts).astimezone().date()


def normalise_date(value, now: float | None = None) -> str:
    """Return YYYY-MM-DD, or '' for empty. Accepts today/tomorrow/yesterday."""
    text = _clean(value, 40).lower()
    if not text:
        return ""
    today = _today(now)
    relatives = {"today": today, "tomorrow": today + timedelta(days=1),
                 "yesterday": today - timedelta(days=1)}
    if text in relatives:
        return relatives[text].isoformat()
    raw = text[:10]
    if not _DATE_RE.match(raw):
        raise CRMError(
            "follow-up date must be YYYY-MM-DD (or today/tomorrow/yesterday)")
    try:
        parsed = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        raise CRMError("that is not a real calendar date") from None
    return parsed.isoformat()


def _string_items(value, *, split_comma: bool = True) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = [value]
    items: list[str] = []
    for entry in raw:
        if entry is None:
            continue
        text = str(entry).replace("\x00", "").strip()
        if not text:
            continue
        if split_comma and isinstance(entry, str):
            parts = re.split(r"[,;\n]+", text)
        else:
            parts = [text]
        for part in parts:
            part = part.strip()
            if part:
                items.append(part)
    return items


def _normalise_emails(value) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in _string_items(value):
        email = item.casefold()
        if len(email) > 120 or not _EMAIL_RE.match(email):
            raise CRMError(f"not a valid email address: {item[:60]}")
        if email not in seen:
            seen.add(email)
            out.append(email)
        if len(out) > MAX_EMAILS:
            raise CRMError(f"a contact can have at most {MAX_EMAILS} emails")
    return out


def _normalise_phones(value) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in _string_items(value):
        phone = _WS_RE.sub(" ", item).strip()
        digits = sum(ch.isdigit() for ch in phone)
        if not _PHONE_RE.match(phone) or digits < 3:
            raise CRMError(f"not a valid phone number: {item[:40]}")
        if phone not in seen:
            seen.add(phone)
            out.append(phone)
        if len(out) > MAX_PHONES:
            raise CRMError(f"a contact can have at most {MAX_PHONES} phones")
    return out


def _normalise_tags(value) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in _string_items(value):
        tag = _clean(item, MAX_TAG_CHARS).casefold()
        if not tag:
            continue
        if len(str(item).strip()) > MAX_TAG_CHARS:
            raise CRMError(f"a tag is too long (max {MAX_TAG_CHARS} chars)")
        if tag not in seen:
            seen.add(tag)
            out.append(tag)
        if len(out) > MAX_TAGS:
            raise CRMError(f"a contact can have at most {MAX_TAGS} tags")
    return out


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(text or "").casefold()).strip("-")
    slug = slug[:32].strip("-")
    if slug and not slug[0].isalpha():
        slug = "c-" + slug
    return slug[:32].rstrip("-")


def _new_id(name: str, emails: list[str], existing: set[str]) -> str:
    base = _slugify(name)
    if not base and emails:
        base = _slugify(emails[0].split("@", 1)[0])
    if not base:
        base = "contact"
    candidate = base
    n = 2
    while candidate in existing:
        suffix = f"-{n}"
        candidate = base[:40 - len(suffix)].rstrip("-") + suffix
        n += 1
        if n > 999:
            raise CRMError("too many contacts with that name")
    return candidate


def _normalise_interaction(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    summary = _clean(item.get("summary"), MAX_INTERACTION_CHARS)
    if not summary:
        return None
    kind = _clean(item.get("kind") or "note", 20).lower()
    if kind not in INTERACTION_KINDS:
        kind = "note"
    return {
        "at": _clean(item.get("at"), 40),
        "kind": kind,
        "summary": summary,
    }


def _normalise_loaded(item: dict) -> dict | None:
    if not isinstance(item, dict):
        return None
    cid = _clean(item.get("id"), 60)
    name = _clean(item.get("name"), MAX_NAME_CHARS)
    if not cid or not name:
        return None
    try:
        emails = _normalise_emails(item.get("emails"))
    except CRMError:
        emails = []
    try:
        phones = _normalise_phones(item.get("phones"))
    except CRMError:
        phones = []
    try:
        tags = _normalise_tags(item.get("tags"))
    except CRMError:
        tags = []
    raw_interactions = item.get("interactions")
    interactions: list[dict] = []
    if isinstance(raw_interactions, list):
        for row in raw_interactions[-MAX_INTERACTIONS:]:
            norm = _normalise_interaction(row)
            if norm:
                interactions.append(norm)
    return {
        "id": cid,
        "name": name,
        "emails": emails,
        "phones": phones,
        "company": _clean(item.get("company"), MAX_COMPANY_CHARS),
        "role": _clean(item.get("role"), MAX_ROLE_CHARS),
        "tags": tags,
        "notes": _clean(item.get("notes"), MAX_NOTES_CHARS),
        "follow_up": _clean(item.get("follow_up"), 10),
        "follow_up_note": _clean(item.get("follow_up_note"),
                                 MAX_FOLLOWUP_NOTE_CHARS),
        "created_at": _clean(item.get("created_at"), 40),
        "updated_at": _clean(item.get("updated_at"), 40),
        "interactions": interactions[-MAX_INTERACTIONS:],
    }


def _path() -> Path:
    return Path(CRM_PATH)


def _load() -> dict:
    with _LOCK:
        path = _path()
        if not path.exists():
            return {"version": 1, "contacts": []}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as e:
            raise CRMError(f"contact store could not be read: "
                           f"{type(e).__name__}") from None
        if not text.strip():
            return {"version": 1, "contacts": []}
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            raise CRMError("contact store is not valid JSON") from None
        if not isinstance(data, dict) or not isinstance(data.get("contacts"), list):
            raise CRMError("contact store is malformed")
        contacts: list[dict] = []
        for item in data["contacts"]:
            norm = _normalise_loaded(item)
            if norm is not None:
                contacts.append(norm)
        return {"version": 1, "contacts": contacts}


def _save(data: dict) -> None:
    with _LOCK:
        path = _path()
        tmp_name = ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=path.parent,
                    prefix=".crm-", suffix=".tmp", delete=False) as fh:
                tmp_name = fh.name
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except OSError as e:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise CRMError(f"contacts could not be saved: "
                           f"{type(e).__name__}") from None


def _audit(name: str, detail: str, status: str = "ok") -> None:
    try:
        from core import audit
        audit.record("crm", name=name, detail=detail[:200], status=status)
    except Exception:
        pass


def _resolve(contacts: list[dict], ref) -> dict:
    text = _clean(ref, 200)
    if not text:
        raise CRMError("which contact? Pass an id, name or email")
    low = text.casefold()
    for contact in contacts:
        if contact["id"].casefold() == low:
            return contact
    for contact in contacts:
        if low in [e.casefold() for e in contact["emails"]]:
            return contact
    for contact in contacts:
        if contact["name"].casefold() == low:
            return contact
    # Unique partial match on name or id (e.g. "jane" -> Jane Doe).
    partial = []
    for contact in contacts:
        name_low = contact["name"].casefold()
        if (contact["id"].casefold().startswith(low)
                or name_low.startswith(low) or low in name_low.split()):
            partial.append(contact)
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(f"{c['name']} [{c['id']}]" for c in partial[:4])
        raise CRMError(
            f"more than one contact matches '{text[:80]}': {names} — use "
            "the id or full name")
    raise CRMError(f"no contact found for '{text[:80]}'")


def _check_unique_email(contacts: list[dict], emails: list[str],
                        *, ignore_id: str = "") -> None:
    for contact in contacts:
        if ignore_id and contact["id"] == ignore_id:
            continue
        shared = sorted(set(emails) & set(contact["emails"]))
        if shared:
            raise CRMError(
                f"a contact with that email already exists: "
                f"{contact['name']} [{contact['id']}]")


def list_contacts(limit: int = DEFAULT_LIST) -> list[dict]:
    """All contacts sorted by name."""
    n = _clamp_int(limit, DEFAULT_LIST, 1, MAX_LIST)
    rows = _load()["contacts"]
    rows.sort(key=lambda c: (c["name"].casefold(), c["id"]))
    return rows[:n]


def get_contact(ref) -> dict | None:
    """Look up one contact by id, email or exact/unique partial name."""
    if not _clean(ref, 200):
        return None
    try:
        return _resolve(_load()["contacts"], ref)
    except CRMError as e:
        if str(e).startswith("no contact found"):
            return None
        raise


def find_contacts(query: str, limit: int = 10) -> list[dict]:
    """Case-folded keyword search across names, emails, company, tags, notes."""
    n = _clamp_int(limit, 10, 1, MAX_LIST)
    q = _clean(query, 120)
    if not q:
        return []
    terms = [t for t in q.casefold().split() if t][:8]
    if not terms:
        return []
    rows: list[tuple[int, dict]] = []
    for contact in _load()["contacts"]:
        name_hay = contact["name"].casefold()
        email_hay = " ".join(contact["emails"]).casefold()
        company_hay = f"{contact['company']} {contact['role']}".casefold()
        hay = " ".join((name_hay, email_hay, company_hay,
                        " ".join(contact["tags"]),
                        contact["notes"].casefold()))
        if not all(term in hay for term in terms):
            continue
        score = sum(hay.count(term) for term in terms)
        if any(term in name_hay for term in terms):
            score += 5
        if any(term in email_hay for term in terms):
            score += 3
        rows.append((score, contact))
    rows.sort(key=lambda pair: (-pair[0], pair[1]["name"].casefold(),
                                pair[1]["id"]))
    return [contact for _, contact in rows[:n]]


def add_contact(name, emails=None, phones=None, company="", role="",
                notes="", tags=None, follow_up="", follow_up_note="",
                now: float | None = None) -> dict:
    """Create a contact. Raises CRMError on invalid or duplicate data."""
    clean_name = _check_len(name, "name", MAX_NAME_CHARS)
    if not clean_name:
        raise CRMError("a contact needs a name")
    clean_emails = _normalise_emails(emails)
    clean_phones = _normalise_phones(phones)
    clean_tags = _normalise_tags(tags)
    clean_company = _check_len(company, "company", MAX_COMPANY_CHARS)
    clean_role = _check_len(role, "role", MAX_ROLE_CHARS)
    clean_notes = _check_len(notes, "notes", MAX_NOTES_CHARS)
    clean_follow_note = _check_len(follow_up_note, "follow-up note",
                                   MAX_FOLLOWUP_NOTE_CHARS)
    clean_follow = normalise_date(follow_up, now)
    if not clean_follow:
        clean_follow_note = ""
    with _LOCK:
        data = _load()
        contacts = data["contacts"]
        _check_unique_email(contacts, clean_emails)
        existing_ids = {c["id"] for c in contacts}
        cid = _new_id(clean_name, clean_emails, existing_ids)
        stamp = _now_iso(now)
        contact = {
            "id": cid,
            "name": clean_name,
            "emails": clean_emails,
            "phones": clean_phones,
            "company": clean_company,
            "role": clean_role,
            "tags": clean_tags,
            "notes": clean_notes,
            "follow_up": clean_follow,
            "follow_up_note": clean_follow_note,
            "created_at": stamp,
            "updated_at": stamp,
            "interactions": [],
        }
        contacts.append(contact)
        _save(data)
    _audit("add", f"added {cid}")
    return contact


def update_contact(ref, **fields) -> dict:
    """Update allowed fields on a contact. Keeps the id stable."""
    allowed = ("name", "emails", "phones", "company", "role", "tags",
               "notes", "follow_up", "follow_up_note")
    provided = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not provided:
        raise CRMError("nothing was given to update")
    with _LOCK:
        data = _load()
        contacts = data["contacts"]
        contact = _resolve(contacts, ref)
        changed: list[str] = []
        if "name" in provided:
            clean_name = _check_len(provided["name"], "name", MAX_NAME_CHARS)
            if not clean_name:
                raise CRMError("a contact needs a name")
            if clean_name != contact["name"]:
                contact["name"] = clean_name
                changed.append("name")
        if "emails" in provided:
            clean_emails = _normalise_emails(provided["emails"])
            _check_unique_email(contacts, clean_emails, ignore_id=contact["id"])
            if clean_emails != contact["emails"]:
                contact["emails"] = clean_emails
                changed.append("emails")
        if "phones" in provided:
            clean_phones = _normalise_phones(provided["phones"])
            if clean_phones != contact["phones"]:
                contact["phones"] = clean_phones
                changed.append("phones")
        for key, limit, label in (("company", MAX_COMPANY_CHARS, "company"),
                                  ("role", MAX_ROLE_CHARS, "role"),
                                  ("notes", MAX_NOTES_CHARS, "notes")):
            if key in provided:
                value = _check_len(provided[key], label, limit)
                if value != contact[key]:
                    contact[key] = value
                    changed.append(key)
        if "tags" in provided:
            clean_tags = _normalise_tags(provided["tags"])
            if clean_tags != contact["tags"]:
                contact["tags"] = clean_tags
                changed.append("tags")
        if "follow_up" in provided:
            clean_follow = normalise_date(provided["follow_up"])
            if clean_follow != contact["follow_up"]:
                contact["follow_up"] = clean_follow
                changed.append("follow_up")
            if not clean_follow and "follow_up_note" not in provided:
                if contact["follow_up_note"]:
                    contact["follow_up_note"] = ""
                    changed.append("follow_up_note")
        if "follow_up_note" in provided:
            value = _check_len(provided["follow_up_note"], "follow-up note",
                               MAX_FOLLOWUP_NOTE_CHARS)
            if not contact["follow_up"] and value:
                raise CRMError("set a follow-up date before adding a note")
            if value != contact["follow_up_note"]:
                contact["follow_up_note"] = value
                changed.append("follow_up_note")
        if not changed:
            return contact
        contact["updated_at"] = _now_iso()
        _save(data)
    _audit("update", f"updated {contact['id']} ({', '.join(changed)})")
    return contact


def remove_contact(ref) -> dict:
    """Delete a contact and return the removed record."""
    with _LOCK:
        data = _load()
        contacts = data["contacts"]
        contact = _resolve(contacts, ref)
        contacts.remove(contact)
        _save(data)
    _audit("remove", f"removed {contact['id']}")
    return contact


def log_interaction(ref, summary, kind: str = "note",
                    now: float | None = None) -> dict:
    """Append an interaction note to a contact (capped, newest last)."""
    clean_summary = _check_len(summary, "interaction summary",
                               MAX_INTERACTION_CHARS)
    if not clean_summary:
        raise CRMError("an interaction needs a short summary")
    clean_kind = _clean(kind or "note", 30).lower()
    clean_kind = _KIND_ALIASES.get(clean_kind, clean_kind)
    if clean_kind not in INTERACTION_KINDS:
        raise CRMError("kind must be one of: " + ", ".join(INTERACTION_KINDS))
    with _LOCK:
        data = _load()
        contacts = data["contacts"]
        contact = _resolve(contacts, ref)
        contact["interactions"].append({
            "at": _now_iso(now),
            "kind": clean_kind,
            "summary": clean_summary,
        })
        if len(contact["interactions"]) > MAX_INTERACTIONS:
            contact["interactions"] = contact["interactions"][-MAX_INTERACTIONS:]
        contact["updated_at"] = _now_iso(now)
        _save(data)
    _audit("log_interaction", f"logged {clean_kind} for {contact['id']}")
    return contact


def set_follow_up(ref, when, note: str | None = None,
                  now: float | None = None) -> dict:
    """Set (or clear, with when='') a contact's next follow-up date."""
    clean_when = normalise_date(when, now)
    clean_note = None
    if note is not None:
        clean_note = _check_len(note, "follow-up note", MAX_FOLLOWUP_NOTE_CHARS)
    with _LOCK:
        data = _load()
        contacts = data["contacts"]
        contact = _resolve(contacts, ref)
        contact["follow_up"] = clean_when
        if not clean_when:
            contact["follow_up_note"] = ""
        elif clean_note is not None:
            contact["follow_up_note"] = clean_note
        contact["updated_at"] = _now_iso(now)
        _save(data)
    _audit("follow_up", f"follow-up {contact['id']}")
    return contact


def _due_from(contacts: list[dict], today: date) -> list[dict]:
    today_iso = today.isoformat()
    due: list[dict] = []
    for contact in contacts:
        when = contact.get("follow_up") or ""
        if not when or when > today_iso:
            continue
        try:
            follow_day = datetime.strptime(when, "%Y-%m-%d").date()
        except ValueError:
            continue
        due.append({
            "id": contact["id"],
            "name": contact["name"],
            "company": contact.get("company") or "",
            "follow_up": when,
            "follow_up_note": contact.get("follow_up_note") or "",
            "days_overdue": max(0, (today - follow_day).days),
        })
    due.sort(key=lambda row: (row["follow_up"], row["name"].casefold(),
                              row["id"]))
    return due


def due_follow_ups(now: float | None = None) -> list[dict]:
    """Contacts whose follow-up date is today or earlier."""
    return _due_from(_load()["contacts"], _today(now))


def stats(now: float | None = None) -> dict:
    contacts = _load()["contacts"]
    due = len(_due_from(contacts, _today(now)))
    with_follow = sum(1 for c in contacts if c.get("follow_up"))
    interactions = sum(len(c.get("interactions") or []) for c in contacts)
    return {
        "contacts": len(contacts),
        "with_follow_up": with_follow,
        "due": due,
        "interactions": interactions,
    }


def briefing_section(now: float | None = None) -> dict:
    """Compact follow-up summary for the morning briefing (local only)."""
    contacts = _load()["contacts"]
    today = _today(now)
    due = _due_from(contacts, today)
    return {
        "total": len(contacts),
        "due": due[:5],
        "due_count": len(due),
    }


# ── Display helpers ─────────────────────────────────────────────────────────
def format_contact(contact: dict, max_interactions: int = 5) -> str:
    lines = [f"{contact.get('name') or '(unknown)'} [id: {contact.get('id') or ''}]"]
    role = " ".join(p for p in (str(contact.get("role") or "").strip(),
                                ("at " + str(contact.get("company")).strip())
                                if contact.get("company") else "") if p)
    if role:
        lines.append(f"Role: {role}")
    if contact.get("emails"):
        lines.append("Email: " + ", ".join(contact["emails"]))
    if contact.get("phones"):
        lines.append("Phone: " + ", ".join(contact["phones"]))
    if contact.get("tags"):
        lines.append("Tags: " + ", ".join(contact["tags"]))
    if contact.get("follow_up"):
        fu = f"Follow-up: {contact['follow_up']}"
        if contact.get("follow_up_note"):
            fu += f" - {contact['follow_up_note']}"
        lines.append(fu)
    interactions = contact.get("interactions") if isinstance(
        contact.get("interactions"), list) else []
    if interactions:
        recent = interactions[-max(1, int(max_interactions)):]
        lines.append("Recent interactions:")
        for row in recent:
            when = str(row.get("at") or "")[:16]
            lines.append(f"- {when} ({row.get('kind') or 'note'}): "
                         f"{row.get('summary') or ''}")
    if contact.get("notes"):
        lines.append("Notes: " + str(contact["notes"]))
    return "\n".join(lines)


def format_followup(row: dict) -> str:
    line = f"{row.get('name') or '(contact)'} [id: {row.get('id') or ''}]: {row.get('follow_up') or ''}"
    overdue = int(row.get("days_overdue") or 0)
    if overdue > 0:
        line += f" ({overdue} day{'s' if overdue != 1 else ''} overdue)"
    if row.get("follow_up_note"):
        line += f" - {row['follow_up_note']}"
    return line


def format_contact_line(contact: dict) -> str:
    """One-line contact summary for listings."""
    parts = [f"{contact.get('name') or '(contact)'} [id: {contact.get('id') or ''}]"]
    role = " ".join(p for p in (contact.get("role") or "",
                                ("at " + contact["company"])
                                if contact.get("company") else "") if p)
    if role:
        parts.append(role)
    if contact.get("emails"):
        parts.append(", ".join(contact["emails"][:2]))
    if contact.get("tags"):
        parts.append("tags: " + ", ".join(contact["tags"][:4]))
    line = "- " + " — ".join(parts)
    if contact.get("follow_up"):
        line += f" (follow-up {contact['follow_up']})"
    return line


# ── /crm command ───────────────────────────────────────────────────────────
COMMAND_HELP = (
    "Personal CRM — local contacts, interactions and follow-ups.\n\n"
    "/crm help — this message\n"
    "/crm status — contacts, interactions and due follow-ups\n"
    "/crm list [n] — saved contacts\n"
    "/crm due — follow-ups due today or earlier\n"
    "/crm find <name or keyword> — look up contacts\n"
    "/crm <request> — ask JARVIS to add, update, log, remove or follow up\n\n"
    "Everything stays in memory/crm.json on this computer; nothing is sent "
    "anywhere."
)

_CRM_PROMPT = (
    "[CRM] The user ran /crm. Use the crm tool to do what they asked: "
    "action=list, find, get, add, update, remove, log, follow_up, due or "
    "status as appropriate. Confirm exactly what changed and never invent "
    "contact details. Everything is local in memory/crm.json; nothing is "
    "sent anywhere. If a change is ambiguous, ask before making it."
)


def _status_reply() -> str:
    s = stats()
    return (f"CRM: {s['contacts']} contact{'s' if s['contacts'] != 1 else ''}, "
            f"{s['interactions']} interaction{'s' if s['interactions'] != 1 else ''}, "
            f"{s['with_follow_up']} follow-up"
            f"{'s' if s['with_follow_up'] != 1 else ''} scheduled, "
            f"{s['due']} due now.")


def _list_reply(limit: int) -> str:
    rows = list_contacts(limit=limit)
    if not rows:
        return "No contacts saved yet. Ask JARVIS to add one."
    lines = [f"{len(rows)} contact(s):"]
    lines += [format_contact_line(c) for c in rows]
    if len(rows) >= limit:
        lines.append(f"(showing up to {limit}; pass a larger number to see more)")
    return "\n".join(lines)


def _due_reply() -> str:
    rows = due_follow_ups()
    if not rows:
        return "No follow-ups are due right now."
    lines = [f"{len(rows)} follow-up(s) due:"]
    lines += ["- " + format_followup(r) for r in rows[:MAX_LIST]]
    return "\n".join(lines)


def _find_reply(query: str) -> str:
    rows = find_contacts(query, limit=10)
    if not rows:
        return f"No contacts match '{_clean(query, 80)}'."
    lines = [f"{len(rows)} contact(s) matching '{_clean(query, 80)}':"]
    lines += [format_contact_line(c) for c in rows]
    return "\n".join(lines)


def command(text: str) -> dict | None:
    """Handle /crm. Returns None, {'kind': 'reply', ...} or {'kind': 'run', ...}."""
    try:
        raw = str(text or "").strip()
        if not raw.startswith("/"):
            return None
        parts = raw.split(None, 1)
        cmd = parts[0].split("@", 1)[0].casefold()
        if cmd != "/crm":
            return None
        rest = parts[1].strip() if len(parts) > 1 else ""
        low = rest.casefold()
        if not rest or low in ("help", "?"):
            return {"kind": "reply", "text": COMMAND_HELP}
        head, _, args = rest.partition(" ")
        head_low = head.casefold()
        args = args.strip()
        try:
            if head_low in ("status", "stats"):
                return {"kind": "reply", "text": _status_reply()}
            if head_low in ("list", "contacts", "all"):
                limit = _clamp_int(args, DEFAULT_LIST, 1, MAX_LIST)
                return {"kind": "reply", "text": _list_reply(limit)}
            if head_low in ("due", "followups", "follow-ups"):
                return {"kind": "reply", "text": _due_reply()}
            if head_low in ("find", "search", "lookup"):
                if not args:
                    return {"kind": "reply",
                            "text": "Tell me what to look for, e.g. /crm find atlas"}
                return {"kind": "reply", "text": _find_reply(args)}
        except CRMError as e:
            return {"kind": "reply", "text": f"CRM: {e}"}
        prompt = _CRM_PROMPT + "\n\nThe user asked: " + _clean(rest, 300)
        return {"kind": "run", "name": "crm", "text": prompt}
    except Exception:
        return {"kind": "reply", "text": "CRM is unavailable right now."}
