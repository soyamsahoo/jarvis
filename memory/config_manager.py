import functools
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent

BASE_DIR    = get_base_dir()
CONFIG_DIR  = BASE_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "api_keys.json"

def ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

def config_exists() -> bool:
    return CONFIG_FILE.exists()


# ── Reading and writing the file ─────────────────────────────────────────────
# Many threads use this file at once: the interface, the conversation loop,
# plugins polling a server, background tasks. Every setter read the file,
# changed one key and rewrote it IN PLACE, which failed two ways:
#
#   * a reader that arrived mid-write saw half a file, parsed nothing, and
#     treated every setting as unset — wake word off, no key, Gemini mode;
#   * a SETTER that arrived mid-write did the same, then wrote its one key into
#     an otherwise empty dict — erasing every other setting for good.
#
# Writes now go to a temporary file that replaces the real one in a single step,
# so a reader sees the old file or the new one and never half of either, and
# setters in this process take turns.
_lock = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


def _write_config(data: dict) -> None:
    ensure_config_dir()
    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=4), encoding="utf-8")
    for attempt in range(20):
        try:
            os.replace(tmp, CONFIG_FILE)
            return
        except PermissionError:
            # Windows: an antivirus scan or a reader can hold the file for a
            # moment. Worth a short wait, never a lost setting.
            if attempt == 19:
                raise
            time.sleep(0.05)


def _read_for_write() -> dict:
    """The current settings, for a setter to change one of them.

    A file that exists but cannot be parsed is set aside as
    api_keys.json.broken-<time> rather than silently replaced by one key — it
    may be a hand edit with a missing comma, and it still holds the user's key."""
    if not CONFIG_FILE.exists():
        return {}
    last = None
    for _ in range(3):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError) as e:
            last = e
            time.sleep(0.05)
    backup = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.broken-{int(time.time())}")
    try:
        os.replace(CONFIG_FILE, backup)
        print(f"[Config] api_keys.json could not be read ({last}) - kept as {backup.name}")
    except Exception:
        pass
    return {}

@_locked
def save_api_keys(gemini_api_key: str) -> None:
    ensure_config_dir()

    data = _read_for_write()

    data["gemini_api_key"] = gemini_api_key.strip()
    if data["gemini_api_key"]:
        data.pop("local_only", None)     # a key given is a choice to use Gemini again
    _write_config(data)

def load_api_keys() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    for attempt in range(3):
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as e:
            if attempt == 2:
                # Plain text: an emoji here raised UnicodeEncodeError on a
                # Windows console, turning a failed read into a crash.
                print(f"[Config] Failed to load api_keys.json: {e}")
                return {}
            time.sleep(0.05)
    return {}

def get_gemini_key() -> str | None:
    return load_api_keys().get("gemini_api_key")

def is_configured() -> bool:
    key = get_gemini_key()
    return bool(key and len(key) > 15)


def get_assistant_name() -> str:
    """Return the configured assistant name, or 'JARVIS' if not set."""
    return load_api_keys().get("assistant_name", "JARVIS") or "JARVIS"


def get_user_name() -> str:
    """Return the configured user name for addressing."""
    return load_api_keys().get("user_name", "")


@_locked
def save_assistant_config(assistant_name: str, user_name: str) -> None:
    """Persist assistant name and user name to config."""
    ensure_config_dir()
    data = _read_for_write()
    data["assistant_name"] = assistant_name.strip() or "JARVIS"
    data["user_name"] = user_name.strip()
    _write_config(data)


# ── Assistant voice ──────────────────────────────────────────────────────────
# Gemini Live prebuilt voices. Names are proper nouns — identical in every
# language, so this list is safe to show verbatim in any locale.
AVAILABLE_VOICES = ["Charon", "Puck", "Kore", "Fenrir", "Aoede"]
DEFAULT_VOICE    = "Charon"


def get_voice() -> str:
    """Return the configured Live voice, falling back to the default if unset
    or if the stored value is not a voice we recognise."""
    v = load_api_keys().get("voice_name", DEFAULT_VOICE) or DEFAULT_VOICE
    return v if v in AVAILABLE_VOICES else DEFAULT_VOICE


@_locked
def save_voice(voice_name: str) -> None:
    """Persist the chosen Live voice. Unknown names collapse to the default so a
    bad value can never reach the API and break the session."""
    ensure_config_dir()
    data = _read_for_write()
    v = (voice_name or "").strip()
    data["voice_name"] = v if v in AVAILABLE_VOICES else DEFAULT_VOICE
    _write_config(data)


def get_wake_word_enabled() -> bool:
    """Whether local wake-word gating is on (assistant sleeps until 'Hey Jarvis')."""
    return load_api_keys().get("wake_word_enabled", False)


@_locked
def save_wake_word_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["wake_word_enabled"] = bool(enabled)
    _write_config(data)


def get_push_to_talk_enabled() -> bool:
    """Hold-a-key-to-speak. When on, the mic is closed unless the chord is held."""
    return load_api_keys().get("push_to_talk_enabled", False)


def save_push_to_talk_enabled(enabled: bool) -> None:
    _save_flag("push_to_talk_enabled", enabled)


HUD_STYLES = ("face", "core")


def get_hud_style() -> str:
    """Which centrepiece the HUD draws: the animated head, or the reactor core.

    Taste, not capability — both render in the same software painter and cost
    about the same. Defaults to the head because that is what MARK LIV shipped
    with; anyone who preferred the older look can switch back in ⚙ and the
    choice survives a restart.
    """
    v = str(load_api_keys().get("hud_style", "face")).strip().lower()
    return v if v in HUD_STYLES else "face"


def save_hud_style(style: str) -> None:
    s = str(style or "").strip().lower()
    _save_flag("hud_style", s if s in HUD_STYLES else "face")


def get_ui_scale() -> float:
    """How much larger than designed the whole interface is drawn, or 0 for
    'work it out from the screen'.

    Read once, before the window exists — Qt only takes a scale factor at
    start-up, so a change here applies on the next launch."""
    try:
        v = float(load_api_keys().get("ui_scale", 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return min(v, 3.0) if v >= 0.5 else 0.0


def save_ui_scale(scale: float) -> None:
    _save_flag("ui_scale", float(scale or 0))


# ── Live-session tuning ──────────────────────────────────────────────────────
# Everything here is optional and has a working default, so an untouched
# config behaves exactly like a configured one. Each value is also a way out:
# if a future model dislikes one of these, set it back and nothing else changes.

def get_thinking_enabled() -> bool:
    """Whether the Live model may spend tokens thinking before it answers.

    Off by default. A voice assistant is judged on how fast it starts talking,
    and the reasoning that actually needs deliberation in this app is delegated
    to the planning tools, which run on a separate non-Live model.
    """
    return bool(load_api_keys().get("thinking_enabled", False))


def save_thinking_enabled(enabled: bool) -> None:
    _save_flag("thinking_enabled", enabled)


def get_turn_tuning() -> dict:
    """How eagerly the server decides you have stopped speaking.

    OFF by default, and that default was earned. Cutting turns shorter looks
    like a free speed win and is not: proactive audio has to judge whether an
    utterance was even addressed to the assistant, and a turn clipped early
    gives it less to judge, so it stays quiet — and the reply to your first
    sentence only arrives once your second one has given it enough context.
    That reads as the assistant being a turn behind, which is far worse than
    the fraction of a second the tuning saves.

    Turn it on with "turn_tuning": {"enabled": true} if your own microphone and
    speaking pace suit it. `silence_ms` is the one that is felt: the pause the
    server sits through before accepting your turn is over.
    """
    cfg = load_api_keys().get("turn_tuning")
    cfg = cfg if isinstance(cfg, dict) else {}

    def _int(key, default, lo, hi):
        try:
            return max(lo, min(hi, int(cfg.get(key, default))))
        except (TypeError, ValueError):
            return default

    return {
        "enabled":    bool(cfg.get("enabled", False)),
        "silence_ms": _int("silence_ms", 550, 200, 3000),
        "prefix_ms":  _int("prefix_ms", 150, 0, 1000),
        # "high" = quicker to decide speech has ended.
        "end_sensitivity":   str(cfg.get("end_sensitivity", "high")).lower(),
        "start_sensitivity": str(cfg.get("start_sensitivity", "default")).lower(),
    }


@_locked
def save_turn_tuning(values: dict) -> None:
    ensure_config_dir()
    data = _read_for_write()
    cur = data.get("turn_tuning")
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    data["turn_tuning"] = cur
    _write_config(data)


def get_proactive_audio_enabled() -> bool:
    """Whether the model gets to decide an utterance was not aimed at it and
    stay quiet.

    On by default — it is what stops the assistant answering the room. But it
    is also the first thing to switch off if replies ever seem to arrive a turn
    late: what looks like lag is usually the model having judged your previous
    sentence as not addressed to it, and only changing its mind once the next
    one arrives.
    """
    return bool(load_api_keys().get("proactive_audio", True))


def save_proactive_audio_enabled(enabled: bool) -> None:
    _save_flag("proactive_audio", enabled)


MEDIA_RESOLUTIONS = ("default", "low", "medium", "high")


def get_media_resolution() -> str:
    """How finely the model tokenises the screenshots and camera frames it is
    sent. 'medium' keeps on-screen text readable at a fraction of the tokens a
    full-resolution frame costs; 'low' is cheaper still but starts losing small
    text, which is most of what screen captures are for."""
    v = str(load_api_keys().get("media_resolution", "medium")).strip().lower()
    return v if v in MEDIA_RESOLUTIONS else "medium"


def save_media_resolution(value: str) -> None:
    v = str(value or "").strip().lower()
    _save_flag("media_resolution", v if v in MEDIA_RESOLUTIONS else "medium")


@_locked
def _save_flag(key: str, value) -> None:
    """Read-modify-write one key without disturbing the rest of the config."""
    ensure_config_dir()
    data = _read_for_write()
    data[key] = bool(value) if isinstance(value, bool) else value
    _write_config(data)


def get_brief_enabled() -> bool:
    return load_api_keys().get("morning_brief_enabled", True)


@_locked
def save_brief_enabled(enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    data["morning_brief_enabled"] = enabled
    _write_config(data)


# ── Privacy blacklist additions ─────────────────────────────────────────────
# The built-in patterns live in core/privacy.py and cannot be removed here:
# this key is only the user's own additions (a bank's name, a private portal).

def get_privacy_extra_patterns() -> list[str]:
    raw = load_api_keys().get("privacy_extra_patterns") or []
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = " ".join(str(item or "").split())[:80]
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out[:100]


@_locked
def save_privacy_extra_patterns(patterns) -> list[str]:
    if isinstance(patterns, str):
        patterns = re.split(r"[\n,]+", patterns)
    clean: list[str] = []
    seen: set[str] = set()
    for item in (patterns or []):
        text = " ".join(str(item or "").split())[:80]
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            clean.append(text)
    clean = clean[:100]
    ensure_config_dir()
    data = _read_for_write()
    data["privacy_extra_patterns"] = clean
    _write_config(data)
    return clean


# ── Telegram bridge ────────────────────────────────────────────────────────
# Bot token and the chat ids allowed to command JARVIS and tap approval
# buttons (core/telegram.py). Pairing adds a chat through a single-use code and
# saves the list here — never edit api_keys.json directly.

def _normalise_chat_ids(raw) -> list[int]:
    if isinstance(raw, (str, int)) and not isinstance(raw, bool):
        raw = [raw]
    if isinstance(raw, (dict, bytes, bytearray)) or not hasattr(raw, "__iter__"):
        return []
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        s = str(item).strip()
        if not s or not s.lstrip("-").isdigit():
            continue
        try:
            n = int(s)
        except (TypeError, ValueError):
            continue
        if n == 0 or abs(n) > 9_000_000_000_000_000_000 or n in seen:
            continue
        seen.add(n)
        out.append(n)
    return out[:50]


def get_telegram_config() -> dict:
    data = load_api_keys()
    return {
        "bot_token": str(data.get("telegram_bot_token") or "").strip(),
        "allowed_chat_ids": _normalise_chat_ids(data.get("telegram_allowed_chat_ids")),
    }


@_locked
def save_telegram_config(bot_token: str | None = None,
                         allowed_chat_ids=None) -> dict:
    """Update the Telegram bot token and/or allowed chat ids.

    Pass `None` to leave a field alone; an empty token removes it. Chat ids
    are normalised to integers (negative ids are valid Telegram groups)."""
    data = _read_for_write()
    if bot_token is not None:
        token = str(bot_token).strip()
        if token:
            data["telegram_bot_token"] = token
        else:
            data.pop("telegram_bot_token", None)
    if allowed_chat_ids is not None:
        data["telegram_allowed_chat_ids"] = _normalise_chat_ids(allowed_chat_ids)
    _write_config(data)
    return get_telegram_config()


# ── Google connector ───────────────────────────────────────────────────────
# OAuth desktop-app client id/secret and the refresh token for Gmail, Calendar,
# Drive, Docs and Sheets (core/google.py). Access tokens live in memory only;
# the refresh token is stored here through the setter - never edit
# api_keys.json directly. Photos scopes are filtered out on save (defence in
# depth: the connector never requests them either).

# Exact read-only whitelist. Anything else - including write scopes and any
# Photos scope - is dropped on save (defence in depth: core/google.py refuses
# them again at request time).
_GOOGLE_ALLOWED_SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
)


def _normalise_google_scopes(raw) -> list[str]:
    if isinstance(raw, str):
        raw = raw.split()
    if isinstance(raw, (dict, bytes, bytearray)) or not hasattr(raw, "__iter__"):
        return []
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s not in _GOOGLE_ALLOWED_SCOPES:
            continue
        if s not in out:
            out.append(s)
    return out[:12]


def get_google_config() -> dict:
    data = load_api_keys()
    client_id = str(data.get("google_oauth_client_id") or "").strip()
    refresh = str(data.get("google_oauth_refresh_token") or "").strip()
    return {
        "client_id": client_id,
        "client_secret": str(data.get("google_oauth_client_secret") or "").strip(),
        "refresh_token": refresh,
        "account_email": str(data.get("google_account_email") or "").strip(),
        "scopes": _normalise_google_scopes(data.get("google_scopes")),
        "configured": bool(client_id),
        "connected": bool(client_id and refresh),
    }


@_locked
def save_google_config(client_id: str | None = None,
                       client_secret: str | None = None,
                       refresh_token: str | None = None,
                       account_email: str | None = None,
                       scopes=None) -> dict:
    """Update Google connector settings. Pass `None` to leave a field alone;
    an empty string clears it. Scopes are whitelisted and Photos is dropped."""
    data = _read_for_write()
    fields = (
        ("google_oauth_client_id", client_id),
        ("google_oauth_client_secret", client_secret),
        ("google_oauth_refresh_token", refresh_token),
        ("google_account_email", account_email),
    )
    for key, value in fields:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            data[key] = text
        else:
            data.pop(key, None)
    if scopes is not None:
        cleaned = _normalise_google_scopes(scopes)
        if cleaned:
            data["google_scopes"] = cleaned
        else:
            data.pop("google_scopes", None)
    _write_config(data)
    return get_google_config()


def disconnect_google() -> dict:
    """Forget the Google refresh token, account and granted scopes; keep the
    OAuth client id/secret so reconnecting is one sign-in."""
    return save_google_config(refresh_token="", account_email="", scopes=[])


# ── Second brain: Obsidian vault + Notion ─────────────────────────────────
# Obsidian is read directly from a local folder; Notion uses an integration
# token stored here (never in code or logs) and the read-only endpoints in
# core/secondbrain.py. Neither connector has a write path.

def get_obsidian_config() -> dict:
    path = str(load_api_keys().get("obsidian_vault_path") or "").strip()
    return {"vault_path": path, "configured": bool(path)}


@_locked
def save_obsidian_config(vault_path: str | None = None) -> dict:
    """Set the Obsidian vault folder. None leaves it alone; '' clears it."""
    data = _read_for_write()
    if vault_path is not None:
        text = str(vault_path).strip().strip('"').strip("'")
        if text:
            data["obsidian_vault_path"] = text
        else:
            data.pop("obsidian_vault_path", None)
    _write_config(data)
    return get_obsidian_config()


def get_notion_config() -> dict:
    token = "".join(str(load_api_keys().get("notion_api_token") or "").split())
    return {"token": token, "configured": bool(token)}


@_locked
def save_notion_config(token: str | None = None) -> dict:
    """Set the Notion integration token. None leaves it alone; '' clears it."""
    data = _read_for_write()
    if token is not None:
        text = "".join(str(token).split())
        if text:
            data["notion_api_token"] = text
        else:
            data.pop("notion_api_token", None)
    _write_config(data)
    return get_notion_config()


def disconnect_notion() -> dict:
    """Forget the Notion integration token."""
    return save_notion_config(token="")


# ── GitHub connector ────────────────────────────────────────────────────
# Read-only personal access token used by core/github.py (repos, issues,
# notifications, Actions runs). Never logged or printed.

def get_github_config() -> dict:
    token = "".join(str(load_api_keys().get("github_token") or "").split())
    return {"token": token, "configured": bool(token)}


@_locked
def save_github_config(token: str | None = None) -> dict:
    """Set the GitHub token. None leaves it alone; '' clears it."""
    data = _read_for_write()
    if token is not None:
        raw = str(token).strip().strip('"').strip("'")
        text = "".join(raw.split())
        if text:
            data["github_token"] = text
        else:
            data.pop("github_token", None)
    _write_config(data)
    return get_github_config()


def disconnect_github() -> dict:
    """Forget the GitHub token."""
    return save_github_config(token="")


# ── Heartbeat daemon ─────────────────────────────────────────────────────────
# Periodic self-check against memory/HEARTBEAT.md (core/heartbeat.py). On by
# default, but the shipped checklist is empty so it makes no model calls until
# the user adds a check. Quiet hours use the same "HH:MM-HH:MM" shape as
# routine quiet hours and wrap past midnight.

HEARTBEAT_DEFAULT_INTERVAL_MIN = 30
HEARTBEAT_MIN_INTERVAL_MIN = 5
HEARTBEAT_MAX_INTERVAL_MIN = 1440
HEARTBEAT_DEFAULT_QUIET_HOURS = "23:00-07:00"


def _normalise_heartbeat_interval(value) -> int:
    if isinstance(value, bool):
        return HEARTBEAT_DEFAULT_INTERVAL_MIN
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return HEARTBEAT_DEFAULT_INTERVAL_MIN
    return max(HEARTBEAT_MIN_INTERVAL_MIN, min(HEARTBEAT_MAX_INTERVAL_MIN, n))


def _normalise_quiet_hours(value) -> str:
    """'23:00-7:00' -> '23:00-07:00'; '' stays empty; junk raises ValueError."""
    text = str(value or "").replace(" ", "").strip()
    if not text:
        return ""
    first, sep, last = text.partition("-")
    if not sep:
        raise ValueError("quiet hours are 'HH:MM-HH:MM'")
    parsed = []
    for part in (first, last):
        if not re.fullmatch(r"\d{1,2}(:\d{1,2})?", part):
            raise ValueError("quiet hours are 'HH:MM-HH:MM'")
        hour, _, minute = part.partition(":")
        h, m = int(hour), int(minute or 0)
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError("quiet hours are 'HH:MM-HH:MM'")
        parsed.append((h, m))
    return "%02d:%02d-%02d:%02d" % (parsed[0][0], parsed[0][1],
                                    parsed[1][0], parsed[1][1])


def get_heartbeat_config() -> dict:
    data = load_api_keys()
    enabled_raw = data.get("heartbeat_enabled", True)
    if isinstance(enabled_raw, bool):
        enabled = enabled_raw
    else:
        enabled = str(enabled_raw).strip().lower() not in ("0", "false", "no", "off")
    try:
        quiet = _normalise_quiet_hours(
            data.get("heartbeat_quiet_hours", HEARTBEAT_DEFAULT_QUIET_HOURS))
    except ValueError:
        quiet = HEARTBEAT_DEFAULT_QUIET_HOURS
    return {
        "enabled": enabled,
        "interval_minutes": _normalise_heartbeat_interval(
            data.get("heartbeat_interval_minutes", HEARTBEAT_DEFAULT_INTERVAL_MIN)),
        "quiet_hours": quiet,
    }


@_locked
def save_heartbeat_config(enabled: bool | None = None,
                          interval_minutes=None,
                          quiet_hours: str | None = None) -> dict:
    """Update heartbeat settings. None leaves a field alone; quiet_hours=''
    clears the quiet window. An invalid quiet window raises ValueError."""
    data = _read_for_write()
    if enabled is not None:
        data["heartbeat_enabled"] = bool(enabled)
    if interval_minutes is not None:
        if isinstance(interval_minutes, bool):
            raise ValueError("interval_minutes must be a number of minutes")
        data["heartbeat_interval_minutes"] = _normalise_heartbeat_interval(
            interval_minutes)
    if quiet_hours is not None:
        data["heartbeat_quiet_hours"] = _normalise_quiet_hours(quiet_hours)
    _write_config(data)
    return get_heartbeat_config()


# ── The sound of the interface ───────────────────────────────────────────────
# On by default, quietly. The palette in core/sound.py is authored so the boot
# chord is the loudest thing in it; at 0.30 it is audible across a room without
# being the first thing anyone comments on. The switch is in CONTROLS.

def get_ui_sound_enabled() -> bool:
    return bool(load_api_keys().get("ui_sound_enabled", True))


def save_ui_sound_enabled(enabled: bool) -> None:
    _save_flag("ui_sound_enabled", bool(enabled))


def get_ui_sound_volume() -> float:
    try:
        value = float(load_api_keys().get("ui_sound_volume", 0.30))
    except (TypeError, ValueError):
        value = 0.30
    return min(1.0, max(0.0, value))


def save_ui_sound_volume(value: float) -> None:
    try:
        v = min(1.0, max(0.0, float(value)))
    except (TypeError, ValueError):
        v = 0.30
    _save_flag("ui_sound_volume", round(v, 2))


# ── Audio devices ────────────────────────────────────────────────────────────
# Stored as device NAMES, not sounddevice indices. Indices shift every time a
# USB device is plugged in or removed, so a saved index silently starts pointing
# at a different microphone. The empty string means "system default", which is
# both the factory setting and what an unresolvable saved device falls back to —
# so unplugging a headset degrades to the built-in speakers instead of crashing.

@_locked
def _patch_config(**fields) -> None:
    """Read-modify-write one or more keys in api_keys.json.

    Every setter in this file open-coded this. Collapsing it here means a new
    setting is one line, and there is one place where a corrupt config file is
    handled instead of nine."""
    ensure_config_dir()
    data = _read_for_write()
    data.update(fields)
    _write_config(data)


def update_config(**fields) -> None:
    """Set one or more top-level settings, leaving every other one as it is.
    For code outside this file that used to rewrite api_keys.json itself."""
    _patch_config(**fields)


def get_input_device() -> str:
    """Microphone device name, or '' for the system default."""
    return (load_api_keys().get("input_device", "") or "").strip()


def save_input_device(name: str) -> None:
    _patch_config(input_device=(name or "").strip())


def get_output_device() -> str:
    """Speaker device name, or '' for the system default."""
    return (load_api_keys().get("output_device", "") or "").strip()


def save_output_device(name: str) -> None:
    _patch_config(output_device=(name or "").strip())


def get_plugin_enabled(plugin_name: str) -> bool:
    """Plugins are enabled by default the moment they're discovered (opt-out model)."""
    return load_api_keys().get("plugins_enabled", {}).get(plugin_name, True)


# ── Per-plugin settings ("tokens" / connection details) ───────────────────────
# Generic store so a plugin can declare its own config fields (PLUGIN_SETTINGS)
# and the settings UI renders + persists them WITHOUT any core edit — keeping the
# drop-in model intact. Values live under plugin_config[<namespace>][<key>].
# A namespace defaults to the plugin name, but a suite of plugins (e.g. the
# several printer plugins) can share ONE namespace.
def get_plugin_config(namespace: str) -> dict:
    """All stored values for a namespace (empty dict if none set yet)."""
    cfg = load_api_keys().get("plugin_config")
    val = cfg.get(namespace) if isinstance(cfg, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_plugin_setting(namespace: str, key: str, default=None):
    """A single value from a namespace, or `default` if unset."""
    return get_plugin_config(namespace).get(key, default)


@_locked
def save_plugin_config(namespace: str, values: dict) -> None:
    """Merge `values` into a namespace's stored config (read-modify-write, like
    every other helper here). Only the provided keys are touched."""
    ensure_config_dir()
    data = _read_for_write()
    pc = data.get("plugin_config")
    if not isinstance(pc, dict):
        pc = {}
    cur = pc.get(namespace)
    if not isinstance(cur, dict):
        cur = {}
    cur.update(values)
    pc[namespace] = cur
    data["plugin_config"] = pc
    _write_config(data)


@_locked
def save_plugin_enabled(plugin_name: str, enabled: bool) -> None:
    ensure_config_dir()
    data = _read_for_write()
    plugins_cfg = data.get("plugins_enabled")
    if not isinstance(plugins_cfg, dict):
        plugins_cfg = {}
    plugins_cfg[plugin_name] = enabled
    data["plugins_enabled"] = plugins_cfg
    _write_config(data)

# ── Providers: local STT/LLM/TTS and non-Gemini APIs ─────────────────────────
# Stored here rather than in a file of their own, for the same reason plugin
# settings are: one config to back up, one already in .gitignore, one place a
# user knows to look.
#
# The important property is what happens when nobody has configured anything.
# `get_provider_mode()` returns "gemini" on a config that has never heard of
# providers, and every caller checks that BEFORE importing the providers
# package — so an ordinary install never executes a line of it. This is the
# whole basis of the claim that the folder costs nothing when unused.
PROVIDER_MODE_GEMINI = "gemini"      # the conversation runs on the Live API
PROVIDER_MODE_PIPELINE = "pipeline"  # STT -> LLM -> TTS, assembled from providers


def _upgrade_ids(block: dict) -> dict:
    """Give every catalog service its own id and its own stored settings.

    One provider serves Ollama, OpenAI, MiniMax and a dozen more, and they used
    to share ONE block of settings under "openai_compat" — so the fallback and
    ② THINKING could not be two different services, picking one overwrote the
    other's address, and an API key typed for MiniMax was sent to OpenAI after
    a switch. Each service is now "<provider>@<entry>", e.g.
    "openai_compat@minimax", with settings of its own.

    An older config is converted as it is read, not by a migration step: the
    shared block moves to the service its "catalog" key names (its key belonged
    to that service and nothing else), and every reference to it follows.
    Writing the providers block back persists it; until then nothing on disk
    changes."""
    creds = block.get("creds")
    if not isinstance(creds, dict):
        return block
    creds = dict(creds)
    moved: dict = {}
    for pid, cfg in list(creds.items()):
        if "@" in pid or not isinstance(cfg, dict):
            continue
        eid = str(cfg.get("catalog") or "").strip()
        if not eid:
            continue
        new = f"{pid}@{eid}"
        creds.setdefault(new, dict(cfg))
        del creds[pid]
        moved[pid] = new
    if not moved:
        return block
    block = dict(block)
    block["creds"] = creds
    pipe = block.get("pipeline")
    if isinstance(pipe, dict):
        block["pipeline"] = {k: moved.get(v, v) for k, v in pipe.items()}
    for key in ("sidecar", "coding"):
        if block.get(key) in moved:
            block[key] = moved[block[key]]
    return block


def get_providers() -> dict:
    """The whole providers block, or an empty dict."""
    val = load_api_keys().get("providers")
    return _upgrade_ids(dict(val)) if isinstance(val, dict) else {}


def get_provider_mode() -> str:
    """Which engine holds the conversation. Defaults to Gemini Live."""
    mode = str(get_providers().get("mode", "") or "").strip().lower()
    return mode if mode in (PROVIDER_MODE_GEMINI, PROVIDER_MODE_PIPELINE) \
        else PROVIDER_MODE_GEMINI


def get_provider_config(provider_id: str) -> dict:
    """Stored settings for one provider — address, model, key, limits."""
    creds = get_providers().get("creds")
    val = creds.get(provider_id) if isinstance(creds, dict) else None
    return dict(val) if isinstance(val, dict) else {}


def get_pipeline() -> dict:
    """Which provider fills each slot of the pipeline engine."""
    val = get_providers().get("pipeline")
    return dict(val) if isinstance(val, dict) else {}


def get_sidecar_provider() -> str:
    """The provider id used for one-shot calls when Gemini cannot answer them,
    or '' for none.

    Separate from the conversation on purpose: these are different jobs with
    different failure modes. Gemini's Live quota and its text quota are separate
    pools, and on the free tier it is the text pool that runs out first — which
    kills document reading, screen reasoning and code generation while the
    conversation carries on. Being able to point only those at another model,
    without changing the voice at all, is the cheapest useful thing this whole
    folder does.
    """
    return str(get_providers().get("sidecar", "") or "").strip()


@_locked
def _patch_providers(**fields) -> None:
    p = get_providers()
    p.update(fields)
    _patch_config(providers=p)


def save_provider_mode(mode: str) -> None:
    mode = (mode or "").strip().lower()
    _patch_providers(mode=mode if mode in (PROVIDER_MODE_GEMINI,
                                           PROVIDER_MODE_PIPELINE)
                     else PROVIDER_MODE_GEMINI)


@_locked
def save_provider_config(provider_id: str, values: dict) -> None:
    """Merge settings for one provider. Only the given keys are touched, so the
    panel can save one field without reading and rewriting the rest."""
    p = get_providers()
    creds = p.get("creds")
    if not isinstance(creds, dict):
        creds = {}
    cur = creds.get(provider_id)
    cur = dict(cur) if isinstance(cur, dict) else {}
    cur.update(values or {})
    creds[provider_id] = cur
    p["creds"] = creds
    _patch_config(providers=p)


@_locked
def save_pipeline(stt: str = None, llm: str = None, tts: str = None) -> None:
    """Set one or more pipeline slots. `None` leaves a slot alone; '' clears it."""
    p = get_providers()
    pipe = p.get("pipeline")
    pipe = dict(pipe) if isinstance(pipe, dict) else {}
    for slot, value in (("stt", stt), ("llm", llm), ("tts", tts)):
        if value is not None:
            pipe[slot] = str(value).strip()
    p["pipeline"] = pipe
    _patch_config(providers=p)


def save_sidecar_provider(provider_id: str) -> None:
    _patch_providers(sidecar=(provider_id or "").strip())


def get_coding_provider() -> str:
    """The service dev_agent writes code with, or '' to use whatever answers
    background requests.

    Its own setting because coding is the one background job where the model
    matters most and the request is longest — somebody may well want a strong
    coding model there and something cheap and fast for reading the screen."""
    return str(get_providers().get("coding", "") or "").strip()


def save_coding_provider(provider_id: str) -> None:
    _patch_providers(coding=(provider_id or "").strip())


def get_sidecar_first() -> bool:
    """Whether the side-call provider is tried BEFORE Gemini rather than after.

    Off by default: measured in core/gemini.py, the Gemini rungs answer a short
    request in well under a second, and a local model on ordinary hardware does
    not. On means something specific — 'I would rather this stayed on my
    machine, and I accept it being slower' — so it is a choice someone makes,
    never a default they inherit.
    """
    return bool(get_providers().get("sidecar_first", False))


def save_sidecar_first(enabled: bool) -> None:
    _patch_providers(sidecar_first=bool(enabled))


@_locked
def save_providers(mode: str = None, pipeline: dict = None, creds: dict = None,
                   sidecar: str = None, sidecar_first: bool = None,
                   coding: str = None) -> None:
    """Write the whole providers block in ONE file write.

    The settings panel used to call five setters in a row — one per provider's
    credentials, then the mode, then the pipeline, then the two side-call
    keys — and every one of them was a separate read-modify-write of
    api_keys.json. Five reads and five writes of the same file, in sequence,
    while the panel's own APPLY was already triggering a reconnect that makes
    main.py write to it too. Any interleaving loses whichever key was written
    first, and the one people noticed was the mode: set MY OWN SETUP, save,
    reopen, and it says Gemini again.

    `None` leaves a section alone; `creds` is merged per provider so a panel
    that only edited one does not have to send the others.
    """
    ensure_config_dir()
    data = _read_for_write()

    block = data.get("providers")
    block = _upgrade_ids(dict(block)) if isinstance(block, dict) else {}

    if mode is not None:
        m = str(mode).strip().lower()
        block["mode"] = m if m in (PROVIDER_MODE_GEMINI,
                                   PROVIDER_MODE_PIPELINE) else PROVIDER_MODE_GEMINI
    if pipeline is not None:
        current = block.get("pipeline")
        current = dict(current) if isinstance(current, dict) else {}
        current.update({k: str(v or "").strip() for k, v in pipeline.items()})
        block["pipeline"] = current
    if creds is not None:
        store = block.get("creds")
        store = dict(store) if isinstance(store, dict) else {}
        for pid, values in (creds or {}).items():
            one = store.get(pid)
            one = dict(one) if isinstance(one, dict) else {}
            one.update(values or {})
            store[pid] = one
        block["creds"] = store
    if sidecar is not None:
        block["sidecar"] = str(sidecar or "").strip()
    if sidecar_first is not None:
        block["sidecar_first"] = bool(sidecar_first)
    if coding is not None:
        block["coding"] = str(coding or "").strip()

    data["providers"] = block
    _write_config(data)


# ── Mobile-to-desktop code dispatch ─────────────────────────────────────────
# Which folders a coding task sent from the phone may target. Every request is
# still gated by core/confirm.py (one-tap approval on phone or desktop) and
# dev_agent's own refusals (home, drives, system folders, protected files).

def _default_dispatch_roots() -> list[str]:
    return [
        str(BASE_DIR),
        str(Path.home() / "Desktop" / "JarvisProjects"),
        str(Path.home() / "Projects"),
        str(Path.home() / "repos"),
        str(Path.home() / "source"),
        str(Path.home() / "Desktop"),
    ]


def _normalise_dispatch_roots(raw) -> list[str]:
    if isinstance(raw, str):
        raw = raw.replace("\r", "\n").split("\n")
    if isinstance(raw, (dict, bytes, bytearray)) or not hasattr(raw, "__iter__"):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, (bool, int, float)):
            continue
        text = str(item or "").replace("\x00", "").strip().strip('"').strip("'")
        if not text or len(text) > 400:
            continue
        key = os.path.normcase(os.path.abspath(os.path.expanduser(text)))
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= 20:
            break
    return out


def get_code_dispatch_config() -> dict:
    data = load_api_keys()
    raw = data.get("code_dispatch_roots")
    if raw is None:
        roots = _default_dispatch_roots()
        configured = False
    else:
        roots = _normalise_dispatch_roots(raw)
        configured = True
    return {"roots": roots, "configured": configured}


@_locked
def save_code_dispatch_roots(roots) -> dict:
    """Set the folders phone-dispatched coding tasks may target."""
    data = _read_for_write()
    cleaned = _normalise_dispatch_roots(roots)
    if cleaned:
        data["code_dispatch_roots"] = cleaned
    else:
        data.pop("code_dispatch_roots", None)
    _write_config(data)
    return get_code_dispatch_config()
