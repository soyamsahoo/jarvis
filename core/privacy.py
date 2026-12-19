"""core/privacy.py — the windows the assistant is not allowed to perceive.

WHY THIS EXISTS
    Workspace awareness, the knowledge graph and the screen tools all read the
    foreground window. A handful of windows are never work: the bank tab, the
    password manager, the private browsing window. A perception layer that
    reads them once has already broken the promise, so the refusal happens
    here — before a title is logged, a screenshot taken or a control read —
    not in a prompt asking the model to please look away.

WHAT IS BLACKLISTED
    Two kinds of default ship in the code and the user can add more in config
    (`privacy_extra_patterns`): password managers/authenticators, and banking /
    payment / crypto, plus private-browsing window markers. Matching is
    deliberately dumb substring matching on the lower-cased app name + title:
    a false positive costs one refusal, a false negative leaks a bank page.

    App name AND title are checked together, because "Chrome —
    New Incognito Tab" carries the signal in the title while "KeePassXC.exe"
    carries it in the app.

CONFIG
    Extra patterns live in config/api_keys.json through
    memory.config_manager. The built-in list is not removable from settings —
    that is the point of a blacklist.
"""
from __future__ import annotations

import threading
import time

from memory import config_manager

# Built-in patterns. Kept specific where a word is common in other contexts
# ("wise.com" not "wise"); broad where the cost of a miss is high ("bank").
DEFAULT_PATTERNS = (
    # Password managers, authenticators and credential UIs.
    "keepass", "1password", "bitwarden", "lastpass", "dashlane", "proton pass",
    "protonpass", "keeper security", "nordpass", "enpass", "roboform",
    "sticky password", "authenticator", "authy", "credential manager",
    "windows credentials", "password manager", "password vault",
    "generate password", "change password", "saved passwords",
    # Banking, payments and crypto.
    "online banking", "mobile banking", "internet banking", "net banking",
    "bank account", "banking", "bank", "iban", "swift code", "credit card",
    "debit card", "wells fargo", "bank of america", "citibank", "chase.com",
    "hsbc", "barclays", "santander", "garanti", "akbank", "ziraat", "halkbank",
    "vakifbank", "yapi kredi", "yapikredi", "is bankasi", "finansbank",
    "denizbank", "revolut", "paypal", "venmo", "cash app", "binance",
    "coinbase", "kraken", "metamask", "ledger live", "payoneer",
    "wise.com", "stripe dashboard",
    # Private browsing.
    "incognito", "inprivate", "private browsing", "private window",
    "private tab", "private mode", "new private window",
)

_EXTRA_TTL = 15.0
_cache_lock = threading.Lock()
_cache_extra: tuple[str, ...] = ()
_cache_at = 0.0


def _norm(text: str) -> str:
    """Fold what a window reports into the shape patterns are written in."""
    return " ".join(str(text or "").casefold().replace("_", " ").split())


def reset_cache() -> None:
    """Forget the cached config patterns. For tests and settings changes."""
    global _cache_extra, _cache_at
    with _cache_lock:
        _cache_extra = ()
        _cache_at = 0.0


def extra_patterns(extra=None) -> tuple[str, ...]:
    """User-added patterns: explicit argument, else config (cached briefly).

    A broken config must not disable the built-in blacklist, so any failure
    here degrades to "no extra patterns" rather than an exception.
    """
    global _cache_extra, _cache_at
    if extra is not None:
        if isinstance(extra, str):
            extra = [extra]
        return tuple(_norm(p) for p in extra if _norm(p))
    now = time.monotonic()
    with _cache_lock:
        if _cache_at and now - _cache_at < _EXTRA_TTL:
            return _cache_extra
    try:
        raw = config_manager.get_privacy_extra_patterns() or []
    except Exception:
        raw = []
    cleaned = tuple(_norm(p) for p in raw if _norm(p))
    with _cache_lock:
        _cache_extra, _cache_at = cleaned, now
    return cleaned


def patterns(extra=None) -> tuple[str, ...]:
    """Every active pattern: the built-ins plus whatever the user added."""
    added = extra_patterns(extra)
    return tuple(DEFAULT_PATTERNS) + tuple(p for p in added if p not in DEFAULT_PATTERNS)


def match(app: str, title: str = "", extra=None) -> str:
    """The pattern that matched, or "" when the window is safe to watch."""
    haystack = _norm(f"{app or ''} {title or ''}")
    if not haystack:
        return ""
    for pat in patterns(extra):
        if pat and pat in haystack:
            return pat
    return ""


def is_private(app: str, title: str = "", extra=None) -> bool:
    """True when this window must not be read, logged, captured or acted on."""
    try:
        return bool(match(app, title, extra))
    except Exception:
        # Privacy fails closed: if the blacklist itself cannot be read, assume
        # the window is private rather than leaking it through a bug.
        return True


def refusal_text() -> str:
    """What the assistant tells the user (and the model) when it refuses."""
    return ("That window is on the privacy blacklist (banking, password "
            "managers, private browsing or a pattern you added), so I will "
            "not read it, capture it or act on it.")


class PrivacyRefusal(RuntimeError):
    """Raised by capture helpers when the foreground window is blacklisted.

    Carries the user-facing refusal sentence as its message, so a caller that
    only knows `str(exc)` still says the right thing.
    """
