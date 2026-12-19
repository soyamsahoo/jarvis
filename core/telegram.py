"""core/telegram.py — Telegram bridge: remote chat commands and 1-tap approvals.

WHAT THIS IS
    One long-polling Bot API client that turns the user's phone into a remote
    control for JARVIS without opening any port on the home network:

      * text messages from paired chats are queued for the Live session, and
        the reply to that turn is sent back to the same chat;
      * approval requests (`core/confirm.py`) are pushed to every paired chat
        with inline Approve / Deny buttons — one tap answers the gate;
      * `/pair CODE` pairs a new chat using a single-use code generated in the
        desktop activity log, so an unknown chat cannot command anything.

SECURITY
    - The bot token lives in config/api_keys.json through
      `memory.config_manager.save_telegram_config` (never written directly).
    - Only chat ids on the allow-list may send commands or approval callbacks;
      anything else is refused and audited. Pairing codes are single-use,
      expire after ten minutes, and are compared in constant time.
    - The token is never included in logs or error strings. Network failures
      report only the exception class or Telegram's own description.

THREADING
    Polling and outgoing network calls each run on their own daemon thread.
    `on_approval`, `send_message` and `reply_for_turn` only enqueue work, so
    they are safe to call from the Qt thread, the asyncio loop, or a worker.
"""

from __future__ import annotations

import hmac
import queue
import secrets
import threading
import time
from typing import Callable, Optional

from core import audit

try:
    import httpx
except Exception:                                   # optional at import time
    httpx = None

API_BASE = "https://api.telegram.org"
POLL_TIMEOUT = 25          # seconds Telegram may hold getUpdates open
REQUEST_TIMEOUT = 20.0
PAIR_TTL = 600.0
MAX_TEXT = 4000
_TURN_TTL = 300.0
_PAIR_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PAIR_LEN = 8

_pair_lock = threading.Lock()
_pair_codes: dict[str, float] = {}


# ── Pairing codes ───────────────────────────────────────────────────────────

def new_pair_code(ttl: float = PAIR_TTL) -> str:
    """Create a single-use pairing code that expires after `ttl` seconds."""
    code = "".join(secrets.choice(_PAIR_ALPHABET) for _ in range(_PAIR_LEN))
    now = time.time()
    with _pair_lock:
        for k in [k for k, exp in _pair_codes.items() if exp <= now]:
            _pair_codes.pop(k, None)
        while len(_pair_codes) >= 5:
            oldest = min(_pair_codes, key=_pair_codes.get)
            _pair_codes.pop(oldest, None)
        _pair_codes[code] = now + max(1.0, float(ttl))
    return code


def _consume_pair_code(code: str) -> bool:
    """True and invalidate the code if it is live; False otherwise."""
    entered = str(code or "").strip().upper()
    if not entered:
        return False
    now = time.time()
    with _pair_lock:
        for k in [k for k, exp in _pair_codes.items() if exp <= now]:
            _pair_codes.pop(k, None)
        for k in list(_pair_codes):
            if _pair_codes[k] > now and hmac.compare_digest(k, entered):
                del _pair_codes[k]
                return True
    return False


# ── Pure formatting / parsing helpers ───────────────────────────────────────

def chat_id_of(value) -> Optional[int]:
    """Normalise a Telegram chat id (positive or negative int)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        n = value
    else:
        s = str(value).strip()
        if not s or not s.lstrip("-").isdigit():
            return None
        try:
            n = int(s)
        except (TypeError, ValueError):
            return None
    if n == 0 or abs(n) > 9_000_000_000_000_000_000:
        return None
    return n


def approval_keyboard(approval_id: str) -> dict:
    """Inline keyboard with one-tap Approve / Deny for an approval id."""
    return {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": f"ap:{approval_id}:1"},
        {"text": "❌ Deny",    "callback_data": f"ap:{approval_id}:0"},
    ]]}


def parse_callback(data) -> Optional[tuple[str, bool]]:
    """Decode a callback data string into (approval_id, accepted)."""
    s = str(data or "")
    if not s.startswith("ap:"):
        return None
    parts = s.split(":")
    if len(parts) != 3 or not parts[1].strip():
        return None
    if parts[2] == "1":
        return parts[1].strip(), True
    if parts[2] == "0":
        return parts[1].strip(), False
    return None


def format_approval_request(title: str, detail: str, timeout: float = 600.0) -> str:
    mins = max(1, int(round(float(timeout or 600.0) / 60.0)))
    lines = ["⚠️ APPROVAL REQUIRED", "", str(title or "Approval needed")]
    if detail:
        lines += ["", str(detail)]
    lines += ["", f"Tap Approve or Deny below — expires in {mins} min."]
    return "\n".join(lines)[:MAX_TEXT]


# ── Bridge ──────────────────────────────────────────────────────────────────

class TelegramBridge:
    """Runs one long-polling thread and one outgoing-message thread."""

    def __init__(self, api_base: str = API_BASE):
        self._api_base = str(api_base or API_BASE).rstrip("/")
        self._token = ""
        self._allowed: list[int] = []
        self._http = None
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._commands: "queue.Queue[dict]" = queue.Queue(maxsize=200)
        self._turns: "queue.Queue[dict]" = queue.Queue(maxsize=20)
        self._outbox: "queue.Queue[dict]" = queue.Queue(maxsize=200)
        self._approval_msgs: dict[str, list[tuple[int, int]]] = {}
        self._denied_reply_at: dict[int, float] = {}
        self._offset = 0
        self._started = False
        self._log_cb: Optional[Callable[[str], None]] = None

    # ── lifecycle ───────────────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return bool(self._started and not self._stop.is_set())

    def _log(self, msg: str) -> None:
        cb = self._log_cb
        if cb:
            try:
                cb(msg)
            except Exception:
                pass

    def start(self, log: Optional[Callable[[str], None]] = None) -> bool:
        """Connect using the token in config. Returns True if polling started."""
        self._log_cb = log
        if self._started:
            return True
        if httpx is None:
            self._log("SYS: Telegram unavailable — httpx is not installed.")
            return False
        try:
            from memory import config_manager as cfg
            conf = cfg.get_telegram_config()
        except Exception as e:
            print(f"[Telegram] config read failed: {type(e).__name__}")
            return False
        token = str(conf.get("bot_token") or "").strip()
        if not token:
            return False
        self._token = token
        self._allowed = [int(x) for x in (conf.get("allowed_chat_ids") or [])]
        try:
            self._http = httpx.Client(timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=10.0))
        except Exception as e:
            print(f"[Telegram] client init failed: {type(e).__name__}")
            return False
        self._stop.clear()
        self._started = True
        if not self._allowed:
            code = new_pair_code()
            self._log(
                f"SYS: Telegram pairing code {code} — send /pair {code} to "
                f"your bot within 10 minutes."
            )
        self._spawn_poll()
        self._spawn_outbox()
        return True

    def stop(self) -> None:
        self._stop.set()
        for t in list(self._threads):
            if t is not threading.current_thread() and t.is_alive():
                t.join(timeout=2.0)
        self._threads = []
        self._started = False
        http, self._http = self._http, None
        if http is not None:
            try:
                http.close()
            except Exception:
                pass
        with self._lock:
            self._approval_msgs.clear()

    def _spawn_poll(self) -> threading.Thread:
        t = threading.Thread(target=self._run_poll, daemon=True,
                             name="telegram-poll")
        self._threads.append(t)
        t.start()
        return t

    def _spawn_outbox(self) -> threading.Thread:
        t = threading.Thread(target=self._run_outbox, daemon=True,
                             name="telegram-outbox")
        self._threads.append(t)
        t.start()
        return t

    # ── Bot API call ────────────────────────────────────────────────────────

    def _call(self, method: str, payload: Optional[dict] = None,
              timeout: Optional[float] = None) -> dict:
        """POST one Bot API method. Never raises; never puts the token in text."""
        token = self._token
        http = self._http
        if not token or http is None:
            return {"ok": False, "description": "bridge not started"}
        url = f"{self._api_base}/bot{token}/{method}"
        try:
            resp = http.post(url, json=payload or {},
                             timeout=timeout or REQUEST_TIMEOUT)
            try:
                data = resp.json()
            except Exception:
                data = {}
            if not isinstance(data, dict):
                data = {}
            if resp.status_code != 200 and data.get("ok") is None:
                data = {"ok": False, "error_code": resp.status_code,
                        "description": f"HTTP {resp.status_code}"}
            return data
        except Exception as e:
            # type only: exception strings from HTTP clients can include the URL
            return {"ok": False, "exception": type(e).__name__}

    # ── polling ─────────────────────────────────────────────────────────────

    def _run_poll(self) -> None:
        http = self._http
        try:
            me = self._call("getMe", {}, timeout=15.0)
            if me.get("ok"):
                uname = str((me.get("result") or {}).get("username") or "").lstrip("@")
                self._log("SYS: Telegram connected" + (f" — @{uname}." if uname else "."))
            else:
                desc = str(me.get("description") or me.get("exception") or "no answer")[:120]
                self._log(f"SYS: Telegram could not connect — {desc}.")
            # Drop updates queued while the bridge was down: a command sent
            # yesterday must not run again after a restart.
            try:
                drain = self._call("getUpdates",
                                   {"offset": -1, "limit": 1, "timeout": 0},
                                   timeout=15.0)
                last = (drain.get("result") or [None])[-1] if drain.get("ok") else None
                if isinstance(last, dict) and last.get("update_id") is not None:
                    self._offset = int(last["update_id"]) + 1
            except Exception:
                pass
            backoff = 1.0
            while not self._stop.is_set():
                data = self._call(
                    "getUpdates",
                    {"timeout": POLL_TIMEOUT, "offset": self._offset,
                     "allowed_updates": ["message", "callback_query"]},
                    timeout=POLL_TIMEOUT + 15.0,
                )
                if self._stop.is_set():
                    break
                if not data.get("ok"):
                    desc = str(data.get("description") or data.get("exception") or "error")[:120]
                    print(f"[Telegram] poll failed: {desc}")
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2.0, 60.0)
                    continue
                backoff = 1.0
                for upd in data.get("result") or []:
                    if not isinstance(upd, dict):
                        continue
                    try:
                        uid = int(upd.get("update_id"))
                    except (TypeError, ValueError):
                        continue
                    if uid >= self._offset:
                        self._offset = uid + 1
                    try:
                        self._handle_update(upd)
                    except Exception as e:
                        print(f"[Telegram] update failed: {type(e).__name__}")
        finally:
            if self._http is http:
                try:
                    http.close()
                except Exception:
                    pass

    # ── outgoing queue ──────────────────────────────────────────────────────

    def _run_outbox(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._outbox.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                kind = item.get("kind")
                if kind == "message":
                    self._send_raw(int(item["chat_id"]), str(item.get("text") or ""), None)
                elif kind == "approval":
                    self._handle_approval_event(item.get("event") or {})
            except Exception as e:
                print(f"[Telegram] outbox item failed: {type(e).__name__}")
            finally:
                self._outbox.task_done()

    def _send_raw(self, chat_id: int, text: str,
                  reply_markup: Optional[dict] = None) -> Optional[int]:
        """Send one (possibly chunked) message. Returns the first message id."""
        if not self._token or self._http is None:
            return None
        raw = str(text or "")
        chunks = [raw[i:i + MAX_TEXT] for i in range(0, len(raw), MAX_TEXT)] or [""]
        first_id: Optional[int] = None
        for idx, chunk in enumerate(chunks):
            payload = {"chat_id": chat_id, "text": chunk or " "}
            if reply_markup is not None and idx == 0:
                payload["reply_markup"] = reply_markup
            data = self._call("sendMessage", payload, timeout=REQUEST_TIMEOUT)
            if not data.get("ok"):
                return None
            if idx == 0:
                mid = (data.get("result") or {}).get("message_id")
                try:
                    first_id = int(mid)
                except (TypeError, ValueError):
                    first_id = None
        return first_id

    def _finish_approval_message(self, chat_id: int, message_id: int,
                                 text: str) -> None:
        data = self._call("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": str(text or "")[:MAX_TEXT],
            "reply_markup": {"inline_keyboard": []},
        }, timeout=REQUEST_TIMEOUT)
        if not data.get("ok"):
            # The message may have been deleted or is too old to edit — a
            # plain follow-up still tells the user what happened.
            self._send_raw(chat_id, text, None)

    # ── outgoing public API (non-blocking) ──────────────────────────────────

    def _is_allowed(self, chat_id: int) -> bool:
        with self._lock:
            return chat_id in self._allowed

    def send_message(self, text: str, chat_id=None) -> bool:
        """Queue a plain message to a paired chat. Returns False if refused."""
        cid = chat_id_of(chat_id)
        if cid is None or not self._is_allowed(cid):
            return False
        if not self._token or self._http is None:
            return False
        try:
            self._outbox.put_nowait({"kind": "message", "chat_id": cid,
                                     "text": str(text or "")})
            return True
        except queue.Full:
            return False

    def mark_turn(self, chat_id) -> None:
        """Remember that a Telegram message started a JARVIS turn."""
        cid = chat_id_of(chat_id)
        if cid is None:
            return
        try:
            self._turns.put_nowait({"chat_id": cid, "at": time.time()})
        except queue.Full:
            pass

    def cancel_turn(self) -> None:
        try:
            self._turns.get_nowait()
        except queue.Empty:
            pass

    def reply_for_turn(self, text: str) -> bool:
        """Send the next assistant reply to the chat whose command started it."""
        if not str(text or "").strip():
            return False
        now = time.time()
        while True:
            try:
                cand = self._turns.get_nowait()
            except queue.Empty:
                return False
            if now - float(cand.get("at") or 0.0) <= _TURN_TTL:
                return self.send_message(text, cand.get("chat_id"))

    def on_approval(self, event: dict) -> None:
        """Approval listener target (any thread): queue the notification."""
        if not isinstance(event, dict):
            return
        if event.get("event") not in ("request", "resolved"):
            return
        if not self._token or self._http is None:
            return
        try:
            self._outbox.put_nowait({"kind": "approval", "event": dict(event)})
        except queue.Full:
            pass

    def _handle_approval_event(self, event: dict) -> None:
        aid = str(event.get("id") or "")
        kind = event.get("event")
        if not aid or kind not in ("request", "resolved"):
            return
        if kind == "request":
            text = format_approval_request(
                str(event.get("title") or "Approval needed"),
                str(event.get("detail") or ""),
                float(event.get("timeout") or 600.0),
            )
            keyboard = approval_keyboard(aid)
            with self._lock:
                chats = list(self._allowed)
            posted: list[tuple[int, int]] = []
            for cid in chats:
                mid = self._send_raw(cid, text, reply_markup=keyboard)
                if mid is not None:
                    posted.append((cid, mid))
            with self._lock:
                if posted:
                    self._approval_msgs[aid] = posted
                if len(self._approval_msgs) > 50:
                    for old in list(self._approval_msgs)[:-50]:
                        self._approval_msgs.pop(old, None)
            return

        accepted = bool(event.get("accepted"))
        source = str(event.get("source") or "")
        title = str(event.get("title") or "Approval")
        if source == "expired":
            verb = "⌛ Expired"
        elif accepted:
            verb = "✅ Approved" + (f" via {source}" if source else "")
        else:
            verb = "❌ Denied" + (f" via {source}" if source else "")
        final = f"{verb} — {title}"
        with self._lock:
            posted = self._approval_msgs.pop(aid, [])
        for cid, mid in posted:
            self._finish_approval_message(cid, mid, final)

    # ── incoming updates ────────────────────────────────────────────────────

    def _handle_update(self, upd: dict) -> None:
        cq = upd.get("callback_query")
        if isinstance(cq, dict):
            self._handle_callback(cq)
            return
        msg = upd.get("message")
        if isinstance(msg, dict):
            self._handle_message(msg)

    def _add_allowed(self, chat_id: int) -> bool:
        with self._lock:
            ids = list(self._allowed)
            changed = chat_id not in ids
            if changed:
                ids.append(chat_id)
        if changed:
            try:
                from memory import config_manager as cfg
                saved = cfg.save_telegram_config(allowed_chat_ids=ids)
            except Exception as e:
                print(f"[Telegram] pairing could not be saved: {type(e).__name__}")
                return False
            new_ids = saved.get("allowed_chat_ids") if isinstance(saved, dict) else ids
            try:
                ids = [int(x) for x in (new_ids or ids)]
            except Exception:
                pass
        with self._lock:
            self._allowed = ids
        return True

    def _handle_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        chat_id = chat_id_of(chat.get("id"))
        text = str(msg.get("text") or "").strip()
        if chat_id is None or not text:
            return

        parts = text.split(None, 1)
        cmd = parts[0].split("@", 1)[0].casefold()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/pair":
            if _consume_pair_code(arg):
                if self._add_allowed(chat_id):
                    self._send_raw(chat_id, "Paired ✓ — this chat can now command JARVIS and approve actions.")
                    try:
                        audit.record("telegram", name="pair", detail="chat paired",
                                     status="ok", extra={"chat_id": chat_id})
                    except Exception:
                        pass
                else:
                    self._send_raw(chat_id, "Pairing could not be saved. Nothing was changed.")
            elif self._is_allowed(chat_id):
                self._send_raw(chat_id, "That pairing code is invalid or expired.")
            else:
                self._send_raw(chat_id, "That pairing code is invalid or expired. Get a fresh code from JARVIS.")
            return

        if not self._is_allowed(chat_id):
            try:
                audit.record("telegram", name="message", detail="unpaired chat",
                             status="denied", extra={"chat_id": chat_id})
            except Exception:
                pass
            now = time.time()
            with self._lock:
                last = self._denied_reply_at.get(chat_id, 0.0)
                send = (now - last) > 60.0
                if send:
                    self._denied_reply_at[chat_id] = now
            if send:
                self._send_raw(chat_id, "This chat is not paired with JARVIS. Send /pair CODE using the code shown on the desktop.")
            return

        if cmd in ("/start", "/help"):
            self._send_raw(
                chat_id,
                "JARVIS Telegram bridge\n\n"
                "Send any text to talk to JARVIS. Approvals arrive here with "
                "Approve / Deny buttons and expire in 10 minutes.\n\n"
                "/pair CODE — pair another chat\n"
                "/id — show this chat's id\n"
                "/triage — triage unread mail and today's calendar\n"
                "/skills — list or run a saved skill\n"
                "/brain — read-only Obsidian vault and Notion notes\n"
                "/crm — local contacts, interactions and follow-ups\n"
                "/code — send a coding task to this workstation (needs approval)\n"
                "/self — what JARVIS is and can do right now",
            )
            return
        if cmd == "/id":
            self._send_raw(chat_id, f"Chat id: {chat_id}")
            return
        if cmd == "/triage":
            try:
                from core import triage as _triage
                res = _triage.command(text)
            except Exception as e:
                print(f"[Telegram] triage command failed: {type(e).__name__}")
                res = None
            if not isinstance(res, dict):
                res = {"kind": "reply", "text": "Triage is unavailable right now."}
            if res.get("kind") == "run":
                try:
                    self._commands.put_nowait({
                        "text": str(res.get("text") or ""),
                        "chat_id": chat_id,
                        "display": text[:200],
                    })
                except queue.Full:
                    self._send_raw(chat_id, "JARVIS is busy right now — try again in a moment.")
            else:
                self._send_raw(chat_id, str(res.get("text") or "Triage is unavailable right now.")[:MAX_TEXT])
            return
        if cmd in ("/skills", "/skill"):
            try:
                from core import skills as _skills
                res = _skills.command(text)
            except Exception as e:
                print(f"[Telegram] skills command failed: {type(e).__name__}")
                res = None
            if not isinstance(res, dict):
                res = {"kind": "reply", "text": "Skills are unavailable right now."}
            if res.get("kind") == "run":
                try:
                    self._commands.put_nowait({
                        "text": str(res.get("text") or ""),
                        "chat_id": chat_id,
                        "display": text[:200],
                    })
                except queue.Full:
                    self._send_raw(chat_id, "JARVIS is busy right now — try again in a moment.")
            else:
                self._send_raw(chat_id, str(res.get("text") or "No skills saved yet.")[:MAX_TEXT])
            return
        if cmd == "/brain":
            try:
                from core import secondbrain as _secondbrain
                res = _secondbrain.command(text)
            except Exception as e:
                print(f"[Telegram] secondbrain command failed: {type(e).__name__}")
                res = None
            if not isinstance(res, dict):
                res = {"kind": "reply", "text": "Second brain is unavailable right now."}
            if res.get("kind") == "run":
                try:
                    self._commands.put_nowait({
                        "text": str(res.get("text") or ""),
                        "chat_id": chat_id,
                        "display": text[:200],
                    })
                except queue.Full:
                    self._send_raw(chat_id, "JARVIS is busy right now — try again in a moment.")
            else:
                self._send_raw(chat_id, str(res.get("text") or "Second brain is unavailable right now.")[:MAX_TEXT])
            return
        if cmd in ("/code", "/dev", "/dispatch"):
            try:
                from core import dispatch as _dispatch

                def _notify(msg, _cid=chat_id):
                    try:
                        self.send_message(str(msg), chat_id=_cid)
                    except Exception:
                        pass

                res = _dispatch.command(text, notify=_notify)
            except Exception as e:
                print(f"[Telegram] code dispatch failed: {type(e).__name__}")
                res = None
            if not isinstance(res, dict):
                res = {"kind": "reply", "text": "Code dispatch is unavailable right now."}
            self._send_raw(chat_id, str(res.get("text") or "Code dispatch is unavailable right now.")[:MAX_TEXT])
            return
        if cmd == "/self":
            try:
                from core import selfmodel as _selfmodel
                res = _selfmodel.command(text)
            except Exception as e:
                print(f"[Telegram] self command failed: {type(e).__name__}")
                res = None
            if not isinstance(res, dict):
                res = {"kind": "reply", "text": "Self-report is unavailable right now."}
            self._send_raw(chat_id, str(res.get("text") or "Self-report is unavailable right now.")[:MAX_TEXT])
            return
        if cmd == "/crm":
            try:
                from core import crm as _crm
                res = _crm.command(text)
            except Exception as e:
                print(f"[Telegram] crm command failed: {type(e).__name__}")
                res = None
            if not isinstance(res, dict):
                res = {"kind": "reply", "text": "CRM is unavailable right now."}
            if res.get("kind") == "run":
                try:
                    self._commands.put_nowait({
                        "text": str(res.get("text") or ""),
                        "chat_id": chat_id,
                        "display": text[:200],
                    })
                except queue.Full:
                    self._send_raw(chat_id, "JARVIS is busy right now — try again in a moment.")
            else:
                self._send_raw(chat_id, str(res.get("text") or "CRM is unavailable right now.")[:MAX_TEXT])
            return

        try:
            self._commands.put_nowait({"text": text[:4000], "chat_id": chat_id})
        except queue.Full:
            self._send_raw(chat_id, "JARVIS is busy right now — try again in a moment.")

    def _handle_callback(self, cq: dict) -> None:
        cq_id = str(cq.get("id") or "")
        msg = cq.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = chat_id_of(chat.get("id"))
        parsed = parse_callback(cq.get("data"))

        if chat_id is None or not self._is_allowed(chat_id):
            if cq_id:
                self._call("answerCallbackQuery",
                           {"callback_query_id": cq_id, "text": "Not authorized."})
            try:
                audit.record("approval", name="telegram callback",
                             detail="unpaired chat", status="denied")
            except Exception:
                pass
            return

        if parsed is None:
            if cq_id:
                self._call("answerCallbackQuery",
                           {"callback_query_id": cq_id, "text": "Unknown action."})
            return

        aid, accepted = parsed
        with self._lock:
            had = aid in self._approval_msgs
        status = "error"
        try:
            from core import confirm
            status = confirm.resolve(accepted, approval_id=aid, source="telegram")
        except Exception as e:
            print(f"[Telegram] approval resolve failed: {type(e).__name__}")

        toast = {
            "approved": "✅ Approved",
            "denied":   "❌ Denied",
            "expired":  "⌛ Expired",
            "missing":  "No longer active",
            "error":    "Could not complete",
        }.get(status, "Done")
        if cq_id:
            self._call("answerCallbackQuery",
                       {"callback_query_id": cq_id, "text": toast})

        # The confirm listener updates stored approval messages. If this bridge
        # did not have that message on record (restart, stale tap), edit the
        # message the callback came from so the buttons disappear anyway.
        mid = msg.get("message_id")
        edit_here = False
        if not had:
            edit_here = True
        elif status in ("missing", "error"):
            edit_here = True
            with self._lock:
                self._approval_msgs.pop(aid, None)
        if edit_here and mid is not None:
            try:
                self._finish_approval_message(chat_id, int(mid), toast)
            except (TypeError, ValueError):
                pass

    # ── queue access for main.py ────────────────────────────────────────────

    def next_command(self) -> Optional[dict]:
        try:
            return self._commands.get_nowait()
        except queue.Empty:
            return None
