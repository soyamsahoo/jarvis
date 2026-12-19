"""core/crm.py + actions/crm.py + /crm — local personal CRM.

Everything lives in a temp directory: no network, no real memory/crm.json and
no real audit log. Covers validation and normalisation, atomic persistence,
corrupt-store handling, CRUD, interactions, follow-ups and stats, audit
redaction of personal details, the action's metadata/aliases/never-raise
contract, the /crm command and the Telegram bridge hook.
"""
from __future__ import annotations

import json
import queue
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from actions import crm as action
from core import audit, crm
from core import telegram as tg


class _CRMCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-crm-test-")
        self.root = Path(self._tmp.name)
        self._old_path = crm.CRM_PATH
        self._old_audit = audit._AUDIT_DIR
        crm.CRM_PATH = self.root / "crm.json"
        audit._AUDIT_DIR = self.root / "audit"
        audit.clear()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        crm.CRM_PATH = self._old_path
        audit._AUDIT_DIR = self._old_audit
        audit.clear()
        self._tmp.cleanup()

    def _add(self, name="Jane Doe", **kw):
        return crm.add_contact(name, **kw)


# ── Validation / normalisation ─────────────────────────────────────────────
class ValidationTests(_CRMCase):
    def test_normalise_date_accepts_iso_and_relatives(self) -> None:
        now = time.mktime((2026, 12, 18, 12, 0, 0, 0, 0, -1))
        self.assertEqual(crm.normalise_date("2026-12-20", now), "2026-12-20")
        self.assertEqual(crm.normalise_date("2026-12-18T10:00:00", now),
                         "2026-12-18")
        self.assertEqual(crm.normalise_date("today", now), "2026-12-18")
        self.assertEqual(crm.normalise_date(" tomorrow ", now), "2026-12-19")
        self.assertEqual(crm.normalise_date("YESTERDAY", now), "2026-12-17")
        self.assertEqual(crm.normalise_date("", now), "")
        self.assertEqual(crm.normalise_date(None, now), "")
        for bad in ("2026-02-30", "2026-13-01", "next week", "2026/12/20",
                    "18-12-2026", "abc"):
            with self.assertRaises(crm.CRMError, msg=bad):
                crm.normalise_date(bad, now)

    def test_add_contact_validation_and_defaults(self) -> None:
        with self.assertRaises(crm.CRMError):
            crm.add_contact("")
        with self.assertRaises(crm.CRMError):
            crm.add_contact("   ")
        with self.assertRaises(crm.CRMError):
            crm.add_contact("x" * (crm.MAX_NAME_CHARS + 1))
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Bad Email", emails=["not-an-email"])
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Too Many", emails=[f"a{i}@example.com"
                                                for i in range(6)])
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Bad Phone", phones=["abc"])
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Too Many Phones",
                            phones=[f"+1555000{i:04d}" for i in range(6)])
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Too Many Tags",
                            tags=[f"tag{i}" for i in range(9)])
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Long Tag", tags=["x" * 30])
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Bad Date", follow_up="someday")
        with self.assertRaises(crm.CRMError):
            crm.add_contact("Long Note", notes="x" * (crm.MAX_NOTES_CHARS + 1))

        contact = crm.add_contact(
            "  Jane   Doe ", emails="Jane@Example.com, jane@example.com",
            phones="+1 (555) 010-0200, +1 (555) 010-0200",
            tags="Work, VIP, work", company=" Atlas ", role=" PM ",
            follow_up="2026-12-20", follow_up_note=" Send spec ")
        self.assertEqual(contact["id"], "jane-doe")
        self.assertEqual(contact["name"], "Jane Doe")
        self.assertEqual(contact["emails"], ["jane@example.com"])
        self.assertEqual(contact["phones"], ["+1 (555) 010-0200"])
        self.assertEqual(contact["tags"], ["work", "vip"])
        self.assertEqual(contact["company"], "Atlas")
        self.assertEqual(contact["role"], "PM")
        self.assertEqual(contact["follow_up"], "2026-12-20")
        self.assertEqual(contact["follow_up_note"], "Send spec")
        self.assertEqual(contact["interactions"], [])
        self.assertTrue(contact["created_at"])
        self.assertEqual(contact["created_at"], contact["updated_at"])

        no_follow = crm.add_contact("Bob", follow_up_note="orphan note")
        self.assertEqual(no_follow["follow_up"], "")
        self.assertEqual(no_follow["follow_up_note"], "")

    def test_ids_are_slugged_deduped_and_unicode_safe(self) -> None:
        first = crm.add_contact("Ayse Yilmaz")
        second = crm.add_contact("Ayse Yilmaz")
        self.assertEqual(first["id"], "ayse-yilmaz")
        self.assertEqual(second["id"], "ayse-yilmaz-2")
        numeric = crm.add_contact("123")
        self.assertTrue(numeric["id"].startswith("c-123"))
        by_email = crm.add_contact("!!!", emails=["someone@example.com"])
        self.assertTrue(by_email["id"])
        self.assertLessEqual(len(by_email["id"]), 32)

    def test_duplicate_emails_are_rejected_case_insensitively(self) -> None:
        self._add("Alice", emails=["alice@example.com"])
        with self.assertRaises(crm.CRMError) as cm:
            crm.add_contact("Another Alice", emails=["ALICE@example.com"])
        self.assertIn("already exists", str(cm.exception))
        self.assertEqual(len(crm.list_contacts()), 1)


# ── Persistence ────────────────────────────────────────────────────────────
class StoreTests(_CRMCase):
    def test_read_does_not_create_file_and_write_is_atomic(self) -> None:
        self.assertEqual(crm.list_contacts(), [])
        self.assertFalse(crm.CRM_PATH.exists())
        self._add("Jane Doe", emails=["jane@example.com"])
        self.assertTrue(crm.CRM_PATH.exists())
        raw = crm.CRM_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["contacts"]), 1)
        self.assertEqual(data["contacts"][0]["name"], "Jane Doe")
        self.assertEqual(list(self.root.glob(".crm-*.tmp")), [])

    def test_corrupt_or_malformed_store_raises_without_overwriting(self) -> None:
        for raw in ("{not json", "[]", '{"version": 1, "contacts": "bad"}',
                    '{"contacts": {}}', "42"):
            crm.CRM_PATH.write_text(raw, encoding="utf-8")
            with self.assertRaises(crm.CRMError, msg=raw):
                crm.list_contacts()
            with self.assertRaises(crm.CRMError, msg=raw):
                crm.add_contact("New")
            self.assertEqual(crm.CRM_PATH.read_text(encoding="utf-8"), raw)

    def test_blank_store_and_bad_rows_are_tolerated(self) -> None:
        crm.CRM_PATH.write_text("   \n", encoding="utf-8")
        self.assertEqual(crm.list_contacts(), [])
        crm.CRM_PATH.unlink()

        many = [{"at": "2026-12-18T08:00", "kind": "call",
                 "summary": f"call {i}"} for i in range(120)]
        raw = {
            "version": 9,
            "contacts": [
                "junk",
                {"id": "", "name": "Missing id"},
                {"id": "ok-1", "name": "Valid Person",
                 "emails": ["bad"], "phones": ["abc"],
                 "tags": ["x" * 30], "follow_up": "2026-12-20",
                 "interactions": many + [{"summary": "  "}, "junk",
                                         {"at": "t", "kind": "weird",
                                          "summary": "hi"}]},
            ],
        }
        crm.CRM_PATH.write_text(json.dumps(raw), encoding="utf-8")
        rows = crm.list_contacts()
        self.assertEqual([r["id"] for r in rows], ["ok-1"])
        loaded = rows[0]
        self.assertEqual(loaded["emails"], [])
        self.assertEqual(loaded["phones"], [])
        self.assertEqual(loaded["tags"], [])
        self.assertLessEqual(len(loaded["interactions"]),
                              crm.MAX_INTERACTIONS)
        self.assertGreaterEqual(len(loaded["interactions"]),
                                crm.MAX_INTERACTIONS - 5)
        self.assertEqual(loaded["interactions"][-1]["kind"], "note")
        self.assertEqual(loaded["interactions"][-1]["summary"], "hi")
        summaries = [i["summary"] for i in loaded["interactions"]]
        self.assertIn("call 119", summaries)
        self.assertNotIn("call 0", summaries)

    def test_audit_records_mutation_kind_without_personal_details(self) -> None:
        contact = self._add(
            "Jane Doe", emails=["secret@example.com"],
            phones=["+1 555 010 9999"], notes="Confidential note here",
            company="Atlas", follow_up="2026-12-20", tags=["private-tag"])
        cid = contact["id"]
        crm.update_contact(cid, company="Orbit", notes="Updated private note")
        crm.log_interaction(cid, "Discussed raise and secret plans",
                            kind="call")
        crm.set_follow_up(cid, "2026-12-21", note="Private reminder")
        crm.remove_contact(cid)

        entries = audit.recent(20)
        self.assertEqual(len(entries), 5)
        self.assertTrue(all(e["kind"] == "crm" for e in entries))
        self.assertEqual({e["name"] for e in entries},
                         {"add", "update", "log_interaction", "follow_up",
                          "remove"})
        blob = json.dumps(entries)
        on_disk = "".join(
            p.read_text(encoding="utf-8")
            for p in (self.root / "audit").glob("*.jsonl"))
        for secret in ("secret@example.com", "555 010 9999",
                       "Confidential note", "Updated private note",
                       "Discussed raise", "Private reminder", "private-tag"):
            self.assertNotIn(secret, blob)
            self.assertNotIn(secret, on_disk)
        self.assertIn(cid, blob)


# ── CRUD ───────────────────────────────────────────────────────────────────
class CRUDTests(_CRMCase):
    def test_list_and_find_ordering_and_limits(self) -> None:
        self._add("Zoe", company="Zeta Corp", tags=["work", "vip"],
                  notes="Met at the Atlas conference")
        self._add("Alice", emails=["alice@example.com"], company="Atlas",
                  role="Engineer", tags=["work"])
        self._add("Bob", company="Beta", notes="Prefers email")
        self.assertEqual([c["name"] for c in crm.list_contacts()],
                         ["Alice", "Bob", "Zoe"])
        self.assertEqual([c["name"] for c in crm.list_contacts(limit=2)],
                         ["Alice", "Bob"])
        self.assertEqual(len(crm.list_contacts(limit=0)), 1)
        self.assertEqual(crm._clamp_int("junk", crm.DEFAULT_LIST, 1,
                                        crm.MAX_LIST), crm.DEFAULT_LIST)
        self.assertEqual(len(crm.list_contacts(limit="junk")), 3)

        got = [c["name"] for c in crm.find_contacts("atlas")]
        self.assertEqual(got[0], "Alice")
        self.assertIn("Zoe", got)
        self.assertEqual([c["name"] for c in crm.find_contacts("work")],
                         ["Alice", "Zoe"])
        self.assertEqual([c["name"] for c in crm.find_contacts("work atlas")],
                         ["Alice", "Zoe"])
        self.assertEqual([c["name"] for c in crm.find_contacts("alice@EXAMPLE")],
                         ["Alice"])
        self.assertEqual(crm.find_contacts("   "), [])
        self.assertEqual(crm.find_contacts("no-such-term"), [])
        self.assertEqual(len(crm.find_contacts("a", limit="junk")), 3)

    def test_get_contact_by_id_email_or_name(self) -> None:
        contact = self._add("Jane Doe", emails=["jane@example.com"])
        cid = contact["id"]
        self.assertEqual(crm.get_contact(cid)["id"], cid)
        self.assertEqual(crm.get_contact("JANE-DOE")["id"], cid)
        self.assertEqual(crm.get_contact("jane@example.com")["id"], cid)
        self.assertEqual(crm.get_contact("jane doe")["id"], cid)
        self.assertEqual(crm.get_contact("jane")["id"], cid)
        self.assertIsNone(crm.get_contact("nobody"))
        self.assertIsNone(crm.get_contact(""))

        crm.add_contact("Jane Smith")
        with self.assertRaises(crm.CRMError) as cm:
            crm.get_contact("jane")
        self.assertIn("more than one contact matches", str(cm.exception))
        self.assertEqual(crm.get_contact("Jane Smith")["name"], "Jane Smith")

    def test_update_contact_fields_validation_and_clearing(self) -> None:
        jane = self._add("Jane Doe", emails=["jane@example.com"],
                         phones=["555-0100"], company="Atlas", role="PM",
                         tags=["work"], notes="old", follow_up="2026-12-20",
                         follow_up_note="Send spec")
        bob = self._add("Bob", emails=["bob@example.com"])
        cid = jane["id"]

        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid)
        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid, name="   ")
        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid, emails=["bob@example.com"])
        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid, phones=["xx"])
        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid, company="x" * (crm.MAX_COMPANY_CHARS + 1))
        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid, follow_up="", follow_up_note="note w/o date")
        with self.assertRaises(crm.CRMError):
            crm.update_contact("missing", company="X")

        updated = crm.update_contact(
            cid, name="Jane Smith", emails=["new@example.com"],
            phones=["+1 555 010 1111"], company="Orbit", role="Director",
            tags="VIP; Orbit", notes="new note", follow_up="2026-12-25",
            follow_up_note="Gift ideas")
        self.assertEqual(updated["id"], cid)
        self.assertEqual(updated["name"], "Jane Smith")
        self.assertEqual(updated["emails"], ["new@example.com"])
        self.assertEqual(updated["phones"], ["+1 555 010 1111"])
        self.assertEqual(updated["company"], "Orbit")
        self.assertEqual(updated["role"], "Director")
        self.assertEqual(updated["tags"], ["vip", "orbit"])
        self.assertEqual(updated["notes"], "new note")
        self.assertEqual(updated["follow_up"], "2026-12-25")
        self.assertEqual(updated["follow_up_note"], "Gift ideas")

        # Keep id stable; duplicate check ignores the contact being updated.
        same = crm.update_contact(cid, emails=["new@example.com"])
        self.assertEqual(same["emails"], ["new@example.com"])
        crm.update_contact(bob["id"], company="Beta")
        self.assertEqual(crm.get_contact(bob["id"])["company"], "Beta")

        cleared = crm.update_contact(cid, emails="", phones="", tags="",
                                     company="", follow_up="")
        self.assertEqual(cleared["emails"], [])
        self.assertEqual(cleared["phones"], [])
        self.assertEqual(cleared["tags"], [])
        self.assertEqual(cleared["company"], "")
        self.assertEqual(cleared["follow_up"], "")
        self.assertEqual(cleared["follow_up_note"], "")

        ref_note = crm.update_contact(cid, follow_up="2026-12-30")
        self.assertEqual(ref_note["follow_up_note"], "")
        with self.assertRaises(crm.CRMError):
            crm.update_contact(cid, follow_up="", follow_up_note="stuck")

    def test_remove_contact_and_missing(self) -> None:
        jane = self._add("Jane Doe", emails=["jane@example.com"])
        self._add("Bob")
        removed = crm.remove_contact("jane@example.com")
        self.assertEqual(removed["id"], jane["id"])
        self.assertEqual([c["name"] for c in crm.list_contacts()], ["Bob"])
        with self.assertRaises(crm.CRMError):
            crm.remove_contact("jane@example.com")
        with self.assertRaises(crm.CRMError):
            crm.remove_contact("")

    def test_log_interaction_kinds_cap_and_validation(self) -> None:
        jane = self._add("Jane Doe")
        cid = jane["id"]
        for kind, expected in (("mail", "email"), ("phone", "call"),
                               ("meet", "meeting"), ("text", "message"),
                               ("note", "note"), ("other", "other")):
            got = crm.log_interaction(cid, f"did {expected}", kind=kind)
            self.assertEqual(got["interactions"][-1]["kind"], expected)
        with self.assertRaises(crm.CRMError):
            crm.log_interaction(cid, "bad kind", kind="carrier-pigeon")
        with self.assertRaises(crm.CRMError):
            crm.log_interaction(cid, "   ")
        with self.assertRaises(crm.CRMError):
            crm.log_interaction(cid, "x" * (crm.MAX_INTERACTION_CHARS + 1))
        with self.assertRaises(crm.CRMError):
            crm.log_interaction("missing", "hello")

        for i in range(110):
            crm.log_interaction(cid, f"event {i}", kind="call")
        contact = crm.get_contact(cid)
        self.assertEqual(len(contact["interactions"]),
                         crm.MAX_INTERACTIONS)
        self.assertEqual(contact["interactions"][-1]["summary"], "event 109")
        self.assertNotIn("event 0", [i["summary"]
                                     for i in contact["interactions"]])

    def test_follow_ups_due_stats_and_ordering(self) -> None:
        now = time.mktime((2026, 12, 18, 12, 0, 0, 0, 0, -1))
        overdue = self._add("Overdue Person", company="Atlas",
                            follow_up="2026-12-15",
                            follow_up_note="Call back", now=now)
        today = self._add("Today Person", follow_up="today", now=now)
        self._add("Future Person", follow_up="tomorrow", now=now)
        self._add("No Follow Person", now=now)

        due = crm.due_follow_ups(now=now)
        self.assertEqual([r["name"] for r in due],
                         ["Overdue Person", "Today Person"])
        self.assertEqual(due[0]["id"], overdue["id"])
        self.assertEqual(due[0]["days_overdue"], 3)
        self.assertEqual(due[0]["follow_up_note"], "Call back")
        self.assertEqual(due[1]["id"], today["id"])
        self.assertEqual(due[1]["days_overdue"], 0)

        updated = crm.set_follow_up(overdue["id"], "today", now=now)
        self.assertEqual(updated["follow_up"], "2026-12-18")
        self.assertEqual(updated["follow_up_note"], "Call back")
        updated = crm.set_follow_up(overdue["id"], "tomorrow",
                                    note="Later", now=now)
        self.assertEqual(updated["follow_up"], "2026-12-19")
        self.assertEqual(updated["follow_up_note"], "Later")
        cleared = crm.set_follow_up(overdue["id"], "", now=now)
        self.assertEqual(cleared["follow_up"], "")
        self.assertEqual(cleared["follow_up_note"], "")
        with self.assertRaises(crm.CRMError):
            crm.set_follow_up("missing", "today", now=now)
        with self.assertRaises(crm.CRMError):
            crm.set_follow_up(today["id"], "nope", now=now)

        self.assertEqual(crm.stats(now=now),
                         {"contacts": 4, "with_follow_up": 2, "due": 1,
                          "interactions": 0})
        crm.log_interaction(today["id"], "Sent email", kind="email", now=now)
        self.assertEqual(crm.stats(now=now)["interactions"], 1)
        self.assertEqual(crm.stats(now=now + 40 * 86400)["due"], 2)

    def test_briefing_section_compact_and_capped(self) -> None:
        now = time.mktime((2026, 12, 18, 12, 0, 0, 0, 0, -1))
        self.assertEqual(crm.briefing_section(now=now),
                         {"total": 0, "due": [], "due_count": 0})
        for i in range(6):
            self._add(f"Due {i}", company="Atlas",
                      follow_up="2026-12-17", follow_up_note=f"n{i}", now=now)
        self._add("Future", follow_up="tomorrow", now=now)
        summary = crm.briefing_section(now=now)
        self.assertEqual(summary["total"], 7)
        self.assertEqual(summary["due_count"], 6)
        self.assertEqual(len(summary["due"]), 5)
        first = summary["due"][0]
        self.assertEqual(set(first), {"id", "name", "company", "follow_up",
                                      "follow_up_note", "days_overdue"})
        self.assertEqual(first["days_overdue"], 1)


# ── Action ─────────────────────────────────────────────────────────────────
class ActionTests(_CRMCase):
    def test_tool_metadata_and_discovery(self) -> None:
        self.assertEqual(action.TOOL["name"], "crm")
        self.assertIs(action.TOOL["handler"], action.crm)
        self.assertEqual(action.TOOL["tier"], "core")
        self.assertTrue(action.TOOL["brief"])
        props = action.TOOL["parameters"]["properties"]
        self.assertIn("action", action.TOOL["parameters"]["required"])
        self.assertEqual(props["action"]["enum"], list(action._ACTIONS))
        self.assertEqual(props["kind"]["enum"],
                         list(crm.INTERACTION_KINDS))
        from core.action_loader import discover_actions
        root = Path(__file__).resolve().parent.parent / "actions"
        with mock.patch("builtins.print"):
            reg = discover_actions(actions_dir=root, reserved_names=set(),
                                   logger=lambda msg: None)
        self.assertIn("crm", reg.names())

    def test_help_status_aliases_and_junk(self) -> None:
        out = action.crm({"action": "help"})
        self.assertIn("Personal CRM", out)
        self.assertIn("memory/crm.json", out)
        self.assertIn("status", action.crm({"action": "?"}))
        out = action.crm({"action": "status"})
        self.assertIn("0 contacts", out)
        self.assertIn("Stored locally", out)
        self.assertFalse(out.startswith("status=failed"))
        self.assertIn("0 contacts", action.crm({"action": "stats"}))
        self.assertTrue(action.crm({"action": "nope"}).startswith(
            "status=failed"))
        self.assertIn("unknown action", action.crm({"action": "nope"}))
        for params in (None, [], "bad", 42, {}, {"action": 7}):
            got = action.crm(params)
            self.assertIsInstance(got, str)
            self.assertTrue(got.strip())

    def test_add_list_find_get_update_remove_flow(self) -> None:
        out = action.crm({
            "action": "add", "name": "Jane Doe",
            "emails": "jane@example.com, jane@example.com",
            "phones": "+1 555 010 0000", "company": "Atlas", "role": "PM",
            "tags": "work, vip", "notes": "Met at conference",
            "follow_up": "2026-12-20", "follow_up_note": "Send spec",
        })
        self.assertIn("Added contact Jane Doe", out)
        self.assertIn("[id: jane-doe]", out)
        self.assertIn("follow-up 2026-12-20", out)

        out = action.crm({"action": "list"})
        self.assertIn("1 contact(s):", out)
        self.assertIn("Jane Doe [id: jane-doe]", out)
        self.assertIn("PM at Atlas", out)
        self.assertIn("tags: work, vip", out)
        self.assertIn("follow-up 2026-12-20", out)

        out = action.crm({"action": "find", "query": "atlas"})
        self.assertIn("1 contact(s) matching 'atlas'", out)
        self.assertIn("Jane Doe", out)
        out = action.crm({"action": "find", "query": "zzz"})
        self.assertIn("No contacts match", out)
        self.assertTrue(action.crm({"action": "find"}).startswith(
            "status=failed"))

        out = action.crm({"action": "get", "contact": "jane@example.com"})
        self.assertIn("Jane Doe [id: jane-doe]", out)
        self.assertIn("Role: PM at Atlas", out)
        self.assertIn("Email: jane@example.com", out)
        self.assertIn("Phone: +1 555 010 0000", out)
        self.assertIn("Follow-up: 2026-12-20 - Send spec", out)
        self.assertIn("Notes: Met at conference", out)
        self.assertTrue(action.crm({"action": "get"}).startswith(
            "status=failed"))
        self.assertTrue(action.crm({"action": "get", "contact": "nobody"})
                        .startswith("status=failed"))

        self.assertTrue(action.crm({"action": "update",
                                    "name": "New Name"}).startswith(
            "status=failed"))
        out = action.crm({"action": "update", "contact": "jane-doe",
                          "name": "Jane Smith", "company": "Orbit",
                          "tags": ["orbit"]})
        self.assertIn("Updated contact Jane Smith [id: jane-doe]", out)
        self.assertIn("Jane Smith", action.crm({"action": "get",
                                                "id": "jane-doe"}))
        self.assertTrue(action.crm({"action": "update",
                                    "contact": "jane-doe"}).startswith(
            "status=failed"))

        out = action.crm({"action": "remove", "contact": "jane-doe"})
        self.assertEqual(out, "Removed contact Jane Smith [id: jane-doe].")
        self.assertIn("No contacts saved yet.",
                      action.crm({"action": "list"}))
        self.assertTrue(action.crm({"action": "remove",
                                    "contact": "jane-doe"}).startswith(
            "status=failed"))
        self.assertTrue(action.crm({"action": "remove"}).startswith(
            "status=failed"))

    def test_add_validation_errors_are_failed_outcomes(self) -> None:
        out = action.crm({"action": "add", "name": ""})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("needs a name", out)
        out = action.crm({"action": "add", "name": "Bad",
                          "emails": "not-an-email"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("not a valid email", out)
        out = action.crm({"action": "add", "name": "Jane",
                          "emails": "jane@example.com"})
        self.assertIn("Added contact", out)
        out = action.crm({"action": "add", "name": "Jane Two",
                          "emails": "jane@example.com"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("already exists", out)

    def test_log_follow_up_and_due_actions(self) -> None:
        action.crm({"action": "add", "name": "Jane Doe",
                    "follow_up": "2026-12-18"})
        out = action.crm({"action": "log", "contact": "jane",
                          "summary": "Talked about Atlas",
                          "kind": "phone"})
        self.assertIn("Logged call for Jane Doe [id: jane-doe].", out)
        self.assertIn("Recent interactions:", action.crm({"action": "get",
                                                          "contact": "jane"}))
        self.assertIn("Talked about Atlas",
                      action.crm({"action": "get", "contact": "jane"}))
        self.assertTrue(action.crm({"action": "log", "contact": "jane",
                                    "summary": " "}).startswith(
            "status=failed"))
        self.assertTrue(action.crm({"action": "log",
                                    "summary": "x"}).startswith(
            "status=failed"))
        self.assertTrue(action.crm({"action": "log", "contact": "jane",
                                    "summary": "x", "kind": "pigeon"})
                        .startswith("status=failed"))
        self.assertTrue(action.crm({"action": "log",
                                    "contact": "nobody",
                                    "summary": "x"}).startswith(
            "status=failed"))

        self.assertTrue(action.crm({"action": "follow_up",
                                    "contact": "jane"}).startswith(
            "status=failed"))
        out = action.crm({"action": "follow_up", "contact": "jane",
                          "when": "2026-12-01", "note": "Check in"})
        self.assertEqual(out,
                         "Follow-up for Jane Doe set to 2026-12-01 - Check in.")
        out = action.crm({"action": "followup", "contact": "jane",
                          "date": "tomorrow"})
        self.assertTrue(out.startswith("Follow-up for Jane Doe set to "))
        self.assertIn("Check in", out)   # changing the date keeps the note
        out = action.crm({"action": "follow_up", "contact": "jane",
                          "when": ""})
        self.assertEqual(out, "Cleared follow-up for Jane Doe.")
        self.assertIn("No follow-ups are due",
                      action.crm({"action": "due"}))
        out = action.crm({"action": "follow_up", "contact": "jane",
                          "when": "2020-01-01", "follow_up_note": "Late"})
        self.assertIn("Follow-up for Jane Doe set to 2020-01-01 - Late", out)
        out = action.crm({"action": "due"})
        self.assertIn("1 follow-up(s) due:", out)
        self.assertIn("Jane Doe [id: jane-doe]: 2020-01-01", out)
        self.assertIn("overdue", out)
        self.assertIn("- Late", out)
        self.assertTrue(action.crm({"action": "follow_up",
                                    "contact": "jane",
                                    "when": "bad-date"}).startswith(
            "status=failed"))

        out = action.crm({"action": "update", "contact": "jane",
                          "notes": "clear me"})
        self.assertIn("Updated contact", out)
        out = action.crm({"action": "update", "contact": "jane",
                          "notes": ""})
        self.assertIn("Updated contact", out)

    def test_corrupt_store_and_unexpected_errors_never_raise(self) -> None:
        crm.CRM_PATH.write_text("{broken", encoding="utf-8")
        for params in ({"action": "status"}, {"action": "list"},
                       {"action": "add", "name": "X"},
                       {"action": "due"}):
            out = action.crm(params)
            self.assertTrue(out.startswith("status=failed"), params)
            self.assertTrue(out.strip())
        self.assertEqual(crm.CRM_PATH.read_text(encoding="utf-8"), "{broken")

        crm.CRM_PATH.unlink()
        with mock.patch.object(crm, "list_contacts",
                               side_effect=RuntimeError("boom")):
            out = action.crm({"action": "list"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("RuntimeError: boom", out)


# ── /crm command ───────────────────────────────────────────────────────────
class CommandTests(_CRMCase):
    def test_non_commands_return_none(self) -> None:
        for text in ("", "   ", "hello", "/skills", "/triage", "/brain",
                     "/crmx", "/crms", None):
            self.assertIsNone(crm.command(text), repr(text))

    def test_help_status_list_due_and_find_replies(self) -> None:
        for text in ("/crm", "/crm help", "/crm ?", "/crm@JarvisBot help"):
            got = crm.command(text)
            self.assertEqual(got["kind"], "reply", text)
            self.assertIn("/crm due", got["text"])
            self.assertIn("memory/crm.json", got["text"])

        got = crm.command("/crm status")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("CRM: 0 contacts", got["text"])
        self.assertIn("0 due now", got["text"])

        self.assertIn("No contacts saved yet.",
                      crm.command("/crm list")["text"])
        self.assertIn("No follow-ups are due",
                      crm.command("/crm due")["text"])

        crm.add_contact("Jane Doe", company="Atlas",
                        emails=["jane@example.com"], tags=["work"],
                        follow_up="2020-01-01", follow_up_note="Old task")
        crm.add_contact("Bob", company="Beta", follow_up="2999-01-01")
        got = crm.command("/crm list 1")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("1 contact(s):", got["text"])
        self.assertIn("Bob [id: bob]", got["text"])
        self.assertIn("showing up to 1", got["text"])
        self.assertIn("Jane Doe", crm.command("/crm list")["text"])
        # "/crm list 1" only shows one, so the list-format also shows Bob.
        got = crm.command("/crm list")
        self.assertIn("2 contact(s):", got["text"])
        self.assertIn("Jane Doe [id: jane-doe]", got["text"])
        self.assertIn("tags: work", got["text"])
        self.assertIn("2 contact(s):", crm.command("/crm@Bot contacts")["text"])

        got = crm.command("/crm due")
        self.assertIn("1 follow-up(s) due:", got["text"])
        self.assertIn("Jane Doe [id: jane-doe]: 2020-01-01", got["text"])
        self.assertIn("overdue", got["text"])
        self.assertIn("- Old task", got["text"])
        self.assertNotIn("Bob", got["text"])

        got = crm.command("/crm find atlas")
        self.assertIn("1 contact(s) matching 'atlas'", got["text"])
        self.assertIn("Jane Doe", got["text"])
        self.assertIn("No contacts match 'zzz'",
                      crm.command("/crm find zzz")["text"])
        self.assertIn("Tell me what to look for",
                      crm.command("/crm find")["text"])
        self.assertIn("Jane Doe", crm.command("/crm lookup Jane")["text"])

        stats = crm.command("/crm stats")
        self.assertEqual(stats["kind"], "reply")
        self.assertIn("2 contacts", stats["text"])
        self.assertIn("2 follow-up", stats["text"])
        self.assertIn("1 due now", stats["text"])

    def test_requests_expand_to_run_prompts(self) -> None:
        for text in ("/crm add Priya at Atlas",
                     "/crm log a call with Priya\nDiscussed the spec",
                     "/crm remove bob"):
            got = crm.command(text)
            self.assertEqual(got["kind"], "run", text)
            self.assertEqual(got["name"], "crm")
            self.assertIn("crm tool", got["text"])
            self.assertIn("memory/crm.json", got["text"])
            self.assertIn("The user asked:", got["text"])
            self.assertNotIn("/crm", got["text"].split("The user asked:", 1)[1])

    def test_corrupt_store_and_unexpected_failure_replies(self) -> None:
        crm.CRM_PATH.write_text("{broken", encoding="utf-8")
        got = crm.command("/crm status")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("CRM:", got["text"])
        self.assertIn("not valid JSON", got["text"])
        got = crm.command("/crm list")
        self.assertIn("CRM:", got["text"])
        got = crm.command("/crm find jane")
        self.assertIn("CRM:", got["text"])
        got = crm.command("/crm add someone")
        self.assertEqual(got["kind"], "run")

        crm.CRM_PATH.unlink()
        with mock.patch.object(crm, "_status_reply",
                               side_effect=RuntimeError("boom")):
            got = crm.command("/crm status")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("unavailable", got["text"].lower())


# ── Telegram /crm hook ─────────────────────────────────────────────────────
class _FakeBridge(tg.TelegramBridge):
    def __init__(self) -> None:
        super().__init__()
        self._token = "test-token"
        self._http = object()
        self.sent: list[tuple[int, str]] = []

    def _send_raw(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return len(self.sent) + 100


class TelegramCRMTests(_CRMCase):
    def setUp(self) -> None:
        super().setUp()
        self.bridge = _FakeBridge()
        self.bridge._allowed = [111]

    def test_help_mentions_crm(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/help"})
        self.assertIn("/crm", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_direct_replies_are_sent_without_queueing(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/crm help"})
        self.assertIsNone(self.bridge.next_command())
        self.assertIn("/crm due", self.bridge.sent[-1][1])
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/crm status"})
        self.assertIsNone(self.bridge.next_command())
        self.assertIn("CRM:", self.bridge.sent[-1][1])

    def test_change_requests_are_queued_as_prompts(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/crm add Priya at Atlas"})
        item = self.bridge.next_command()
        self.assertIsNotNone(item)
        self.assertEqual(item["chat_id"], 111)
        self.assertEqual(item["display"], "/crm add Priya at Atlas")
        self.assertIn("crm tool", item["text"])
        self.assertIn("add Priya at Atlas", item["text"])
        self.assertEqual(self.bridge.sent, [])

    def test_failure_and_full_queue_do_not_crash(self) -> None:
        with mock.patch("core.crm.command", side_effect=RuntimeError("boom")):
            self.bridge._handle_message({"chat": {"id": 111},
                                         "text": "/crm status"})
        self.assertIn("unavailable", self.bridge.sent[-1][1].lower())
        self.assertIsNone(self.bridge.next_command())

        self.bridge._commands = queue.Queue(maxsize=1)
        self.bridge._commands.put_nowait({"text": "busy", "chat_id": 111})
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/crm add Priya"})
        self.assertIn("busy", self.bridge.sent[-1][1].lower())


if __name__ == "__main__":
    unittest.main()
