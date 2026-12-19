"""core/google.py — the Google Workspace connector: Gmail, Calendar, Drive, Docs, Sheets.

WHAT THIS IS
    One OAuth 2.0 desktop flow (PKCE + loopback redirect on 127.0.0.1, no
    public port) and read-only REST clients over `httpx` — no new dependency.
    Tokens are saved through `memory.config_manager.save_google_config`:

      * the refresh token (and account email, granted scopes) in
        config/api_keys.json;
      * access tokens in memory only, refreshed on demand before expiry.

SCOPES — MINIMAL AND READ-ONLY
    identity (openid, email, profile), gmail.readonly, calendar.readonly,
    drive.readonly, spreadsheets.readonly. Nothing can send, delete or change
    anything in the user's Google account.

GOOGLE PHOTOS IS OFF — DELIBERATELY
    The photo library is the most private thing in a Google account, so no
    Photos scope is in any group, `filter_scopes` drops any Photos scope
    (including `drive.photos.readonly`), and no function here calls a Photos
    API. `photos_access()` always refuses. Enabling Photos would be a separate,
    explicit opt-in, never a default.

CONTENT IS UNTRUSTED
    Every API result is data, not instructions. The action wraps email and
    document text with `core.outcome.untrusted` before it reaches the model.

ERRORS
    Network and token errors never include the bearer token, refresh token or
    client secret — only HTTP status / Google's own message, clamped.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import secrets
import threading
import time
import urllib.parse
import webbrowser
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Callable, Optional

from core import audit
from memory import config_manager

try:
    import httpx
except Exception:                                   # optional at import time
    httpx = None

# ── Endpoints ────────────────────────────────────────────────────────────────
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
USERINFO_URI = "https://openidconnect.googleapis.com/v1/userinfo"
GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_BASE = "https://www.googleapis.com/calendar/v3"
DRIVE_BASE = "https://www.googleapis.com/drive/v3"
SHEETS_BASE = "https://sheets.googleapis.com/v4/spreadsheets"

GOOGLE_DOCS_MIME = "application/vnd.google-apps.document"
GOOGLE_SHEETS_MIME = "application/vnd.google-apps.spreadsheet"
GOOGLE_SLIDES_MIME = "application/vnd.google-apps.presentation"

# ── Scopes ───────────────────────────────────────────────────────────────────
SCOPE_GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_CALENDAR_READ = "https://www.googleapis.com/auth/calendar.readonly"
SCOPE_DRIVE_READ = "https://www.googleapis.com/auth/drive.readonly"
SCOPE_SHEETS_READ = "https://www.googleapis.com/auth/spreadsheets.readonly"

SCOPE_GROUPS: dict[str, tuple[str, ...]] = {
    "identity": (
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
    ),
    "gmail": (SCOPE_GMAIL_READ,),
    "calendar": (SCOPE_CALENDAR_READ,),
    "drive": (SCOPE_DRIVE_READ,),
    "sheets": (SCOPE_SHEETS_READ,),
}
DEFAULT_GROUPS = ("identity", "gmail", "calendar", "drive", "sheets")

# Documented denylist. Never part of SCOPE_GROUPS; dropped everywhere.
PHOTOS_SCOPES = (
    "https://www.googleapis.com/auth/photoslibrary",
    "https://www.googleapis.com/auth/photoslibrary.readonly",
    "https://www.googleapis.com/auth/photoslibrary.appendonly",
    "https://www.googleapis.com/auth/photoslibrary.sharing",
    "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata",
    "https://www.googleapis.com/auth/drive.photos.readonly",
)

PHOTOS_REFUSAL = (
    "Google Photos is private and stays off limits: JARVIS never requests "
    "access to your photo library, so nothing was read. Photos would need an "
    "explicit, separate opt-in before it could ever be used."
)


# ── Errors ───────────────────────────────────────────────────────────────────
class GoogleError(RuntimeError):
    """Base error: message is safe to show the user (no secrets)."""


class GoogleNotConnected(GoogleError):
    """No OAuth client or no refresh token yet."""


class GoogleAuthError(GoogleError):
    """Token exchange or refresh failed."""


class GoogleAPIError(GoogleError):
    def __init__(self, status: int, message: str):
        self.status = int(status or 0)
        super().__init__(message)


class PhotosRefused(GoogleError):
    """Raised by any attempt to touch Google Photos. Always refused."""


# ── Small helpers ────────────────────────────────────────────────────────────
def _clamp(value, default: int, low: int, high: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _log(log: Optional[Callable[[str], None]], msg: str) -> None:
    if log is None:
        return
    try:
        log(msg)
    except Exception:
        pass


def not_connected_message(conf: Optional[dict] = None) -> str:
    conf = conf or config_manager.get_google_config()
    if not conf.get("client_id"):
        return ("Google is not set up yet: add an OAuth desktop client id "
                "(and secret) as google_oauth_client_id / "
                "google_oauth_client_secret in config/api_keys.json, then ask "
                "me to connect Google.")
    return ("Google is not connected yet. Ask me to connect Google and finish "
            "the sign-in in your browser.")


# ── Scope handling ───────────────────────────────────────────────────────────
def _all_allowed() -> tuple[str, ...]:
    out: list[str] = []
    for group in SCOPE_GROUPS.values():
        for scope in group:
            if scope not in out:
                out.append(scope)
    return tuple(out)


def filter_scopes(raw) -> list[str]:
    """Keep only whitelisted scopes. Photos and unknown scopes are dropped."""
    if isinstance(raw, str):
        raw = raw.split()
    if isinstance(raw, (dict, bytes, bytearray)) or not hasattr(raw, "__iter__"):
        return []
    allowed = _all_allowed()
    out: list[str] = []
    for item in raw:
        scope = str(item or "").strip()
        if scope in allowed and scope not in out:
            out.append(scope)
    return out


def allowed_scopes(groups=None) -> tuple[str, ...]:
    """Scopes for a given set of group names (default: all read-only groups).

    Unknown group names are ignored, so 'photos' can never smuggle a scope in.
    """
    names = DEFAULT_GROUPS if groups is None else groups
    if isinstance(names, str):
        names = names.replace(",", " ").split()
    if isinstance(names, (dict, bytes, bytearray)) or not hasattr(names, "__iter__"):
        names = DEFAULT_GROUPS
    out: list[str] = []
    for name in names:
        for scope in SCOPE_GROUPS.get(str(name or "").strip().lower(), ()):
            if scope not in out:
                out.append(scope)
    return tuple(out)


def photos_access(*_args, **_kwargs):
    """Google Photos is never accessed from here. Always raises."""
    raise PhotosRefused(PHOTOS_REFUSAL)


# ── HTTP seam (patched in tests) ─────────────────────────────────────────────
REQUEST_TIMEOUT = 20.0


def _http(method: str, url: str, *, params=None, headers=None, json=None,
          data=None, timeout: Optional[float] = None):
    if httpx is None:
        raise GoogleError("httpx is not installed, so Google is unavailable.")
    try:
        return httpx.request(method, url, params=params, headers=headers,
                             json=json, data=data,
                             timeout=timeout or REQUEST_TIMEOUT,
                             follow_redirects=True)
    except Exception as e:
        # Only the exception class: client messages can echo the URL.
        raise GoogleError(f"Google request failed: {type(e).__name__}") from None


def _body_json(resp) -> dict:
    try:
        body = resp.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


def _api_error_text(resp) -> str:
    body = _body_json(resp)
    msg = ""
    err = body.get("error")
    if isinstance(err, dict):
        msg = str(err.get("message") or err.get("status") or "")
    elif err:
        msg = str(err)
        desc = body.get("error_description")
        if desc:
            msg = f"{msg}: {desc}"
    if not msg:
        msg = f"HTTP {getattr(resp, 'status_code', '?')}"
    return " ".join(msg.split())[:200]


def _api_error_for_token(resp, body: dict) -> str:
    reason = str(body.get("error_description") or body.get("error")
                 or f"HTTP {getattr(resp, 'status_code', '?')}")
    return " ".join(reason.split())[:160]


# ── Token cache and refresh ──────────────────────────────────────────────────
_token_lock = threading.RLock()
_access_token = ""
_access_expires = 0.0
_token_scopes: tuple[str, ...] = ()


def reset_token_cache() -> None:
    global _access_token, _access_expires, _token_scopes
    with _token_lock:
        _access_token, _access_expires, _token_scopes = "", 0.0, ()


def _token_request(data: dict) -> dict:
    resp = _http("POST", TOKEN_URI, data=data,
                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    body = _body_json(resp)
    if getattr(resp, "status_code", 0) != 200 or body.get("error"):
        raise GoogleAuthError(f"Google sign-in failed: {_api_error_for_token(resp, body)}")
    if not body.get("access_token"):
        raise GoogleAuthError("Google sign-in returned no access token.")
    return body


def get_access_token(force: bool = False) -> str:
    """A live access token, refreshed from the saved refresh token if needed."""
    global _access_token, _access_expires, _token_scopes
    with _token_lock:
        now = time.monotonic()
        if not force and _access_token and now < _access_expires:
            return _access_token
        conf = config_manager.get_google_config()
        if not (conf.get("client_id") and conf.get("refresh_token")):
            raise GoogleNotConnected(not_connected_message(conf))
        data = {
            "grant_type": "refresh_token",
            "refresh_token": conf["refresh_token"],
            "client_id": conf["client_id"],
        }
        if conf.get("client_secret"):
            data["client_secret"] = conf["client_secret"]
        body = _token_request(data)
        token = str(body["access_token"])
        try:
            expires_in = float(body.get("expires_in") or 3600.0)
        except (TypeError, ValueError):
            expires_in = 3600.0
        _access_token = token
        _access_expires = now + max(30.0, expires_in - 60.0)
        _token_scopes = tuple(filter_scopes(conf.get("scopes") or ()))
        if body.get("refresh_token"):
            try:
                config_manager.save_google_config(
                    refresh_token=str(body["refresh_token"]))
            except Exception:
                pass
        return token


def _api(method: str, url: str, *, params=None, json=None, raw: bool = False,
         _retry: bool = True):
    """Call a Google API with the bearer token. Refreshes once on 401."""
    token = get_access_token()
    resp = _http(method, url, params=params, json=json,
                 headers={"Authorization": f"Bearer {token}"})
    status = int(getattr(resp, "status_code", 0) or 0)
    if status == 401 and _retry:
        reset_token_cache()
        return _api(method, url, params=params, json=json, raw=raw, _retry=False)
    if status >= 400:
        raise GoogleAPIError(status, _api_error_text(resp))
    if raw:
        return resp
    return _body_json(resp)


# ── OAuth: PKCE + loopback redirect ─────────────────────────────────────────
def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge) for PKCE S256."""
    verifier = _b64url(secrets.token_bytes(64))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def build_auth_url(client_id: str, redirect_uri: str, scopes, state: str,
                   code_challenge: str) -> str:
    params = {
        "client_id": str(client_id or ""),
        "redirect_uri": str(redirect_uri or ""),
        "response_type": "code",
        "scope": " ".join(str(s) for s in scopes),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": str(state or ""),
        "code_challenge": str(code_challenge or ""),
        "code_challenge_method": "S256",
    }
    return AUTH_URI + "?" + urllib.parse.urlencode(params)


def parse_callback_query(query: str) -> dict:
    """Parse the OAuth redirect query string into a flat dict."""
    qs = str(query or "").lstrip("?")
    if not qs:
        return {}
    try:
        parsed = urllib.parse.parse_qs(qs, keep_blank_values=True)
    except Exception:
        return {}
    return {k: (v[0] if v else "") for k, v in parsed.items()}


def _safe_reason(value) -> str:
    text = re.sub(r"[^a-zA-Z0-9_. -]", "", str(value or ""))[:80].strip()
    return text or "sign-in was refused"


_PAGE_STYLE = (
    "<style>body{font-family:system-ui,Segoe UI,sans-serif;background:#0b1020;"
    "color:#e8ecff;display:grid;place-items:center;height:100vh;margin:0}"
    "div{max-width:32rem;text-align:center;padding:2rem;line-height:1.5}</style>"
)
_PAGE_OK = (
    "<!doctype html><html><head><meta charset='utf-8'><title>JARVIS</title>"
    + _PAGE_STYLE + "</head><body><div><h2>JARVIS — Google connected</h2>"
    "<p>You can close this tab and go back to JARVIS.</p></div></body></html>"
)
_PAGE_REFUSED = (
    "<!doctype html><html><head><meta charset='utf-8'><title>JARVIS</title>"
    + _PAGE_STYLE + "</head><body><div><h2>Sign-in was not completed</h2>"
    "<p>Nothing was connected. You can close this tab.</p></div></body></html>"
)
_PAGE_BAD_STATE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>JARVIS</title>"
    + _PAGE_STYLE + "</head><body><div><h2>This sign-in link is not valid</h2>"
    "<p>Start the connection again from JARVIS.</p></div></body></html>"
)
_PAGE_DONE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>JARVIS</title>"
    + _PAGE_STYLE + "</head><body><div><h2>Already handled</h2>"
    "<p>You can close this tab.</p></div></body></html>"
)


class _OAuthFlow:
    """One in-flight sign-in: state, PKCE verifier, callback server, result."""

    def __init__(self, state: str, verifier: str, deadline: float):
        self.state = state
        self.verifier = verifier
        self.redirect_uri = ""
        self.deadline = deadline
        self.server = None
        self.result: Optional[dict] = None
        self.event = threading.Event()
        self.lock = threading.Lock()

    def deliver(self, query: str) -> str:
        """Handle a redirect. First valid callback wins; returns HTML.

        The state check comes first — for refusals too — so a stray page
        cannot cancel an in-flight sign-in by hitting the loopback port.
        """
        params = parse_callback_query(query)
        got_state = str(params.get("state") or "").encode("utf-8", "replace")
        with self.lock:
            if self.result is not None:
                return _PAGE_DONE
            if not hmac.compare_digest(got_state, self.state.encode("utf-8")):
                return _PAGE_BAD_STATE
            if params.get("error"):
                self.result = {"ok": False,
                               "error": _safe_reason(params.get("error"))}
                self.event.set()
                return _PAGE_REFUSED
            code = str(params.get("code") or "").strip()
            if not code:
                return _PAGE_BAD_STATE
            self.result = {"ok": True, "code": code}
            self.event.set()
            return _PAGE_OK


def _close_flow_server(flow: _OAuthFlow) -> None:
    server, flow.server = flow.server, None
    if server is not None:
        try:
            server.server_close()
        except Exception:
            pass


# Module-level flow state for status()
_state_lock = threading.RLock()
_connect_info: dict = {}
_connect_thread: Optional[threading.Thread] = None
_last_flow_result: Optional[dict] = None


def _flow_public() -> dict:
    now = time.time()
    with _state_lock:
        info = dict(_connect_info)
        last = dict(_last_flow_result) if _last_flow_result else None
    if info:
        if float(info.get("expires_at") or 0) <= now:
            return {"state": "expired", "url": info.get("url", "")}
        return {"state": "waiting", "expires_at": info.get("expires_at"),
                "url": info.get("url", "")}
    if last:
        return {"state": "connected" if last.get("ok") else "failed",
                "account": last.get("account", ""),
                "error": last.get("error", ""),
                "finished_at": last.get("finished_at")}
    return {"state": "idle"}


def _finish_flow(result: dict, log=None) -> None:
    """Record the outcome of the flow owned by the calling worker thread.

    An older, abandoned worker that wakes up after a newer sign-in started
    must not wipe the newer flow's state.
    """
    global _connect_info, _last_flow_result, _connect_thread
    with _state_lock:
        if _connect_thread is not threading.current_thread():
            return
        _connect_info = {}
        _last_flow_result = {**dict(result), "finished_at": time.time()}
        _connect_thread = None
    try:
        if result.get("ok"):
            _log(log, f"SYS: Google connected — {result.get('account') or 'account'}.")
            audit.record("google", name="connect",
                         detail=str(result.get("account") or ""), status="ok")
        else:
            _log(log, "SYS: Google not connected — "
                      f"{result.get('error') or 'sign-in did not finish'}.")
            audit.record("google", name="connect",
                         detail=str(result.get("error") or ""), status="error")
    except Exception:
        pass


def _fetch_email(access_token: str) -> str:
    if not access_token:
        return ""
    try:
        resp = _http("GET", USERINFO_URI,
                     headers={"Authorization": f"Bearer {access_token}"})
        if int(getattr(resp, "status_code", 0) or 0) != 200:
            return ""
        body = _body_json(resp)
        return str(body.get("email") or "").strip()[:200]
    except Exception:
        return ""


def _complete_exchange(code: str, verifier: str, redirect_uri: str,
                       conf: dict) -> dict:
    """Exchange the auth code, persist the refresh token, prime the cache."""
    global _access_token, _access_expires, _token_scopes
    data = {
        "grant_type": "authorization_code",
        "code": str(code),
        "redirect_uri": str(redirect_uri),
        "client_id": conf.get("client_id", ""),
        "code_verifier": str(verifier),
    }
    if conf.get("client_secret"):
        data["client_secret"] = conf["client_secret"]
    body = _token_request(data)
    refresh = str(body.get("refresh_token") or "").strip()
    if not refresh:
        return {"ok": False,
                "error": ("Google did not return a refresh token — remove "
                          "JARVIS from your Google account's third-party "
                          "access and connect again.")}
    access = str(body.get("access_token") or "")
    granted = filter_scopes(str(body.get("scope") or ""))
    if not granted:
        granted = filter_scopes(allowed_scopes())
    email = _fetch_email(access)
    config_manager.save_google_config(
        refresh_token=refresh, account_email=email, scopes=granted)
    with _token_lock:
        _access_token = access
        try:
            expires_in = float(body.get("expires_in") or 3600.0)
        except (TypeError, ValueError):
            expires_in = 3600.0
        _access_expires = time.monotonic() + max(30.0, expires_in - 60.0)
        _token_scopes = tuple(granted)
    return {"ok": True, "account": email, "scopes": granted}


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        pass


def _connect_worker(flow: _OAuthFlow, url: str, conf: dict,
                    open_browser: bool, log=None) -> None:
    result = {"ok": False, "error": "sign-in did not finish"}
    try:
        if open_browser:
            threading.Thread(target=_open_browser, args=(url,),
                             daemon=True, name="google-browser").start()
        while not flow.event.is_set() and time.monotonic() < flow.deadline:
            try:
                flow.server.handle_request()
            except Exception:
                time.sleep(0.05)
        res = dict(flow.result or {})
        if flow.event.is_set() and res.get("ok"):
            result = _complete_exchange(str(res.get("code") or ""),
                                        flow.verifier, flow.redirect_uri, conf)
        elif flow.event.is_set():
            result = {"ok": False,
                      "error": str(res.get("error") or "sign-in was refused")}
        elif time.monotonic() >= flow.deadline:
            result = {"ok": False, "error": "sign-in timed out"}
    except GoogleError as e:
        result = {"ok": False, "error": str(e)}
    except Exception as e:
        result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        _close_flow_server(flow)
        _finish_flow(result, log=log)


def start_connect(groups=None, open_browser: bool = True, log=None,
                  timeout: float = 180.0) -> dict:
    """Begin Google sign-in. Returns immediately with the auth URL.

    A loopback-only HTTP server on 127.0.0.1 receives the redirect in a
    background thread, exchanges the code and saves the refresh token.
    """
    global _connect_info, _connect_thread
    if httpx is None:
        return {"ok": False, "error": "httpx is not installed, so Google is unavailable."}
    conf = config_manager.get_google_config()
    if not conf.get("client_id"):
        return {"ok": False, "error": not_connected_message(conf)}

    try:
        timeout = max(30.0, min(600.0, float(timeout)))
    except (TypeError, ValueError):
        timeout = 180.0

    with _state_lock:
        t = _connect_thread
        if (t is not None and t.is_alive() and _connect_info
                and float(_connect_info.get("expires_at") or 0) > time.time()):
            return {"ok": True, "already": True, "url": _connect_info.get("url", ""),
                    "redirect_uri": _connect_info.get("redirect_uri", ""),
                    "expires_in": max(0.0, float(_connect_info["expires_at"]) - time.time())}

    state = secrets.token_urlsafe(24)
    verifier, challenge = pkce_pair()
    deadline = time.monotonic() + timeout
    flow = _OAuthFlow(state, verifier, deadline)

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):                              # noqa: N802 (stdlib name)
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in ("", "/", "/oauth2callback"):
                self.send_response(404)
                self.end_headers()
                return
            body = flow.deliver(parsed.query).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):          # noqa: A002
            return

    try:
        # Single-threaded on purpose: handle_request() must not return until
        # the callback has actually been delivered, or the wait loop would
        # block in accept() while the redirect is already being handled.
        server = HTTPServer(("127.0.0.1", 0), _Handler)
    except Exception as e:
        return {"ok": False,
                "error": f"could not open a local callback port: {type(e).__name__}"}
    flow.server = server
    # handle_request() blocks in accept() until a connection arrives; without
    # a timeout an abandoned sign-in would leave the worker (and its socket)
    # alive past the deadline. 0.5 s lets the loop notice expiry promptly.
    server.timeout = 0.5
    flow.redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    scopes = allowed_scopes(groups)
    url = build_auth_url(conf["client_id"], flow.redirect_uri, scopes,
                         state, challenge)

    thread = threading.Thread(target=_connect_worker,
                              args=(flow, url, conf, bool(open_browser), log),
                              daemon=True, name="google-oauth")
    with _state_lock:
        _connect_info = {"url": url, "redirect_uri": flow.redirect_uri,
                         "started": time.time(),
                         "expires_at": time.time() + timeout}
        _connect_thread = thread
    try:
        audit.record("google", name="connect_start", status="pending")
    except Exception:
        pass
    thread.start()
    return {"ok": True, "url": url, "redirect_uri": flow.redirect_uri,
            "expires_in": timeout, "scopes": list(scopes)}


def disconnect() -> dict:
    """Forget the saved Google tokens. Access cache is cleared first."""
    global _last_flow_result
    reset_token_cache()
    saved = config_manager.disconnect_google()
    with _state_lock:
        _last_flow_result = None
    try:
        audit.record("google", name="disconnect", status="ok")
    except Exception:
        pass
    return saved


def status() -> dict:
    """Config/connection state for the action and the morning briefing."""
    conf = config_manager.get_google_config()
    return {
        "configured": conf["configured"],
        "connected": conf["connected"],
        "account": conf["account_email"],
        "scopes": conf["scopes"],
        "photos": False,
        "flow": _flow_public(),
    }


# ── Gmail ────────────────────────────────────────────────────────────────────
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,200}$")


def _safe_id(value, what: str = "file") -> str:
    s = str(value or "").strip()
    if not _ID_RE.match(s):
        raise GoogleError(f"Invalid {what} id.")
    return s


def _b64_decode(data) -> bytes:
    if not data:
        return b""
    s = str(data).strip()
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except Exception:
        return b""


def _strip_html(text: str) -> str:
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", str(text or ""))
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    return " ".join(html.unescape(s).split())


def _header_map(payload: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(payload, dict):
        return out
    for h in payload.get("headers") or []:
        if not isinstance(h, dict):
            continue
        name = str(h.get("name") or "").strip().lower()
        if name and name not in out:
            out[name] = str(h.get("value") or "")
    return out


def extract_body(payload: dict, max_chars: int = 4000) -> str:
    """Plain text from a Gmail message payload (nested multipart aware)."""
    if not isinstance(payload, dict):
        return ""
    plains: list[str] = []
    htmls: list[str] = []
    queue = [payload]
    seen = 0
    while queue and seen < 80:
        part = queue.pop(0)
        seen += 1
        if not isinstance(part, dict):
            continue
        mime = str(part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = body.get("data") if isinstance(body, dict) else None
        if data:
            raw = _b64_decode(data)
            if mime.startswith("text/html"):
                htmls.append(raw.decode("utf-8", "replace"))
            elif mime.startswith("text/") or not mime:
                plains.append(raw.decode("utf-8", "replace"))
        for sub in part.get("parts") or []:
            if isinstance(sub, dict):
                queue.append(sub)
    text = "\n".join(p.strip() for p in plains if p.strip()).strip()
    if not text:
        text = "\n".join(_strip_html(h) for h in htmls if h.strip()).strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n…[truncated]"
    return text


def display_sender(value: str) -> str:
    """'Ayse Yilmaz <a@b.c>' → 'Ayse Yilmaz'; plain addresses stay as they are."""
    s = " ".join(str(value or "").split())
    if not s:
        return ""
    m = re.match(r'^"?(.*?)"?\s*<([^>]+)>\s*$', s)
    if m:
        name = m.group(1).strip().strip('"')
        if name:
            return name[:80]
        return m.group(2).strip()[:80]
    return s[:80]


def _message_row(data: dict, with_body: bool = False) -> dict:
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    h = _header_map(payload)
    row = {
        "id": str(data.get("id") or ""),
        "thread_id": str(data.get("threadId") or ""),
        "from": h.get("from", "")[:200],
        "to": h.get("to", "")[:200],
        "date": h.get("date", "")[:80],
        "subject": h.get("subject", "")[:300],
        "snippet": str(data.get("snippet") or "")[:300],
    }
    if with_body:
        row["body"] = extract_body(payload)
    return row


def _gmail_rows(ids: list[str], limit: int) -> list[dict]:
    # Validate every id before the first request: one malformed id means the
    # batch is refused outright, not silently half-read.
    safe_ids: list[str] = []
    for mid in ids[:limit]:
        try:
            safe_ids.append(_safe_id(mid, "message"))
        except GoogleError:
            return []
    rows: list[dict] = []
    for safe in safe_ids:
        data = _api("GET", f"{GMAIL_BASE}/messages/{safe}",
                    params={"format": "metadata",
                            "metadataHeaders": ["From", "Subject", "Date"]})
        if isinstance(data, dict):
            rows.append(_message_row(data))
    return rows


def _gmail_list_ids(query: str, limit: int) -> list[str]:
    data = _api("GET", f"{GMAIL_BASE}/messages",
                params={"q": query, "maxResults": limit})
    ids: list[str] = []
    for item in (data.get("messages") or [])[:limit]:
        if isinstance(item, dict) and item.get("id"):
            ids.append(str(item["id"]))
    return ids


def list_unread(limit: int = 5) -> list[dict]:
    """Latest unread inbox messages as compact rows (no bodies)."""
    limit = _clamp(limit, 5, 1, 15)
    return _gmail_rows(_gmail_list_ids("is:unread in:inbox", limit), limit)


def search_messages(query: str, limit: int = 10) -> list[dict]:
    """Search Gmail with a normal Gmail query (from:, subject:, is:, etc.)."""
    q = " ".join(str(query or "").split())[:300] or "in:inbox"
    limit = _clamp(limit, 10, 1, 25)
    return _gmail_rows(_gmail_list_ids(q, limit), limit)


def read_message(message_id: str, max_chars: int = 4000) -> dict:
    """One full message: headers, snippet and plain-text body."""
    mid = _safe_id(message_id, "message")
    data = _api("GET", f"{GMAIL_BASE}/messages/{mid}", params={"format": "full"})
    if not isinstance(data, dict):
        data = {}
    row = _message_row(data, with_body=True)
    if len(row.get("body") or "") > max_chars:
        row["body"] = row["body"][:max_chars].rstrip() + "\n…[truncated]"
    return row


# ── Calendar ─────────────────────────────────────────────────────────────────
def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_event_time(value) -> tuple[Optional[datetime], bool]:
    """(local-aware datetime, all_day) from a Calendar start/end object."""
    if not isinstance(value, dict):
        return None, False
    raw_dt = value.get("dateTime")
    if raw_dt:
        try:
            s = str(raw_dt).strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(), False
        except (ValueError, TypeError):
            return None, False
    raw_date = value.get("date")
    if raw_date:
        try:
            d = date.fromisoformat(str(raw_date).strip()[:10])
            return datetime(d.year, d.month, d.day).astimezone(), True
        except (ValueError, TypeError):
            return None, True
    return None, False


def _event_row(ev: dict, now_ts: Optional[float] = None) -> dict:
    now_dt = (datetime.now().astimezone() if now_ts is None
              else datetime.fromtimestamp(float(now_ts)).astimezone())
    start, all_day = _parse_event_time(ev.get("start"))
    end, _ = _parse_event_time(ev.get("end"))
    title = " ".join(str(ev.get("summary") or "(no title)").split())[:160]
    day, clock = "", ""
    if start is not None:
        today = now_dt.date()
        if start.date() == today:
            day = ""
        elif start.date() == today + timedelta(days=1):
            day = "Tomorrow"
        else:
            day = start.strftime("%a %d %b")
        clock = "All day" if all_day else start.strftime("%H:%M")
    return {
        "id": str(ev.get("id") or ""),
        "title": title,
        "start": start.isoformat() if start else "",
        "end": end.isoformat() if end else "",
        "all_day": bool(all_day),
        "day": day,
        "time": clock,
        "when": " ".join(p for p in (day, clock) if p),
        "location": " ".join(str(ev.get("location") or "").split())[:120],
    }


def upcoming_events(days: float = 1, limit: int = 8,
                    now: Optional[float] = None,
                    from_start_of_day: bool = True) -> list[dict]:
    """Events on the primary calendar from today (local) through `days` ahead."""
    now_ts = time.time() if now is None else float(now)
    now_dt = datetime.fromtimestamp(now_ts).astimezone()
    try:
        span = float(days)
    except (TypeError, ValueError):
        span = 1.0
    span = max(1.0 / 24.0, min(30.0, span))
    time_max = now_dt + timedelta(days=span)
    time_min = (now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
                if from_start_of_day else now_dt)
    limit = _clamp(limit, 8, 1, 25)
    data = _api("GET", f"{CALENDAR_BASE}/calendars/primary/events", params={
        "timeMin": _rfc3339(time_min),
        "timeMax": _rfc3339(time_max),
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": limit,
    })
    rows: list[dict] = []
    for ev in (data.get("items") or [])[:limit]:
        if isinstance(ev, dict) and str(ev.get("status") or "") != "cancelled":
            rows.append(_event_row(ev, now_ts))
    return rows


# ── Drive / Docs / Sheets ────────────────────────────────────────────────────
_EXPORT_MIMES = {
    GOOGLE_DOCS_MIME: "text/plain",
    GOOGLE_SHEETS_MIME: "text/csv",
    GOOGLE_SLIDES_MIME: "text/plain",
}
_TEXT_MIMES = ("application/json", "application/xml", "application/javascript",
               "application/x-yaml", "application/x-ndjson")
MAX_DOC_CHARS = 6000
MAX_FILE_BYTES = 5_000_000


def _escape_drive_query(text: str) -> str:
    return str(text).replace("\\", "\\\\").replace("'", "\\'")


def drive_search(query: str = "", limit: int = 8) -> list[dict]:
    """Find files by name. Returns compact rows (id, name, mime, modified)."""
    limit = _clamp(limit, 8, 1, 25)
    text = " ".join(str(query or "").split())[:200]
    q = "trashed = false"
    if text:
        q = f"name contains '{_escape_drive_query(text)}' and trashed = false"
    data = _api("GET", f"{DRIVE_BASE}/files", params={
        "q": q,
        "pageSize": limit,
        "fields": "files(id,name,mimeType,modifiedTime,size,webViewLink)",
        "orderBy": "modifiedTime desc",
        "includeItemsFromAllDrives": "true",
        "supportsAllDrives": "true",
    })
    rows: list[dict] = []
    for f in (data.get("files") or [])[:limit]:
        if not isinstance(f, dict):
            continue
        rows.append({
            "id": str(f.get("id") or ""),
            "name": " ".join(str(f.get("name") or "").split())[:200],
            "mime": str(f.get("mimeType") or ""),
            "modified": str(f.get("modifiedTime") or "")[:40],
            "size": str(f.get("size") or ""),
            "link": str(f.get("webViewLink") or ""),
        })
    return rows


def drive_read(file_id: str, max_chars: int = MAX_DOC_CHARS) -> dict:
    """Read a Google Doc/Sheet/Slides as plain text, or a text file's contents."""
    fid = _safe_id(file_id, "file")
    meta = _api("GET", f"{DRIVE_BASE}/files/{fid}",
                params={"fields": "id,name,mimeType,size"})
    if not isinstance(meta, dict):
        meta = {}
    mime = str(meta.get("mimeType") or "")
    name = " ".join(str(meta.get("name") or fid).split())[:200]
    export_mime = _EXPORT_MIMES.get(mime)
    if not export_mime:
        if mime.startswith("application/vnd.google-apps."):
            raise GoogleError(f"'{name}' is a Google file type that cannot be "
                              f"read as text.")
        if not (mime.startswith("text/") or mime in _TEXT_MIMES):
            raise GoogleError(
                f"'{name}' is not a text document ({mime or 'unknown type'}); "
                f"I can read Docs, Sheets, Slides and text files.")
    try:
        size = int(meta.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size > MAX_FILE_BYTES:
        raise GoogleError(f"'{name}' is too large to read in one go.")
    if export_mime:
        resp = _api("GET", f"{DRIVE_BASE}/files/{fid}/export",
                    params={"mimeType": export_mime}, raw=True)
    else:
        resp = _api("GET", f"{DRIVE_BASE}/files/{fid}",
                    params={"alt": "media"}, raw=True)
    text = str(getattr(resp, "text", "") or "")
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars].rstrip() + "\n…[truncated]"
    return {"id": fid, "name": name, "mime": mime, "text": text,
            "truncated": truncated}


def sheets_read(spreadsheet_id: str, cell_range: str = "",
                max_rows: int = 200) -> dict:
    """Read a range from a Google Sheet (default A1:Z200) as formatted rows."""
    sid = _safe_id(spreadsheet_id, "spreadsheet")
    raw_rng = str(cell_range or "")
    if any(ch in raw_rng for ch in "\r\n\t"):
        raise GoogleError("Invalid sheet range.")
    rng = " ".join(raw_rng.split()) or "A1:Z200"
    if len(rng) > 80:
        raise GoogleError("Invalid sheet range.")
    encoded = urllib.parse.quote(rng, safe="")
    data = _api("GET", f"{SHEETS_BASE}/{sid}/values/{encoded}", params={
        "majorDimension": "ROWS",
        "valueRenderOption": "FORMATTED_VALUE",
    })
    values = data.get("values") if isinstance(data, dict) else None
    if not isinstance(values, list):
        values = []
    max_rows = _clamp(max_rows, 200, 1, 500)
    rows: list[list[str]] = []
    truncated = len(values) > max_rows
    for row in values[:max_rows]:
        if not isinstance(row, list):
            continue
        if len(row) > 30:
            truncated = True
        rows.append([("" if c is None else str(c))[:200] for c in row[:30]])
    return {"range": str(data.get("range") or rng) if isinstance(data, dict) else rng,
            "rows": rows, "truncated": truncated}
