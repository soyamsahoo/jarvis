"""core/github.py — read-only GitHub connector.

WHAT THIS IS
    One personal access token (saved as `github_token` in
    config/api_keys.json) makes the user's GitHub readable to JARVIS: who they
    are, unread notifications, open issues and pull requests assigned to them,
    a repository summary and recent GitHub Actions runs.

    Every call is a read: GET /user, GET /notifications, GET /issues,
    GET /repos/{owner}/{repo} and GET /repos/{owner}/{repo}/actions/runs.
    Nothing creates, comments, closes, merges, pushes or changes settings, and
    the connector never reads private repository content through the API.

PRIVACY / SECURITY
    The token is sent only to https://api.github.com in the Authorization
    header. It is never placed in a URL, error message or log; any response
    text echoed back in an error has the token redacted. Redirects are not
    followed, so the header cannot be forwarded elsewhere. Returned titles,
    descriptions and URLs are untrusted external text — the `github` action
    wraps them with `core.outcome.untrusted`.

NEVER RAISES AT THE ACTION; these helpers raise typed GitHubError subclasses
whose messages are safe to show the user.
"""
from __future__ import annotations

import re
from typing import Optional

from memory import config_manager

try:
    import httpx
except Exception:                                   # optional at import time
    httpx = None

API_BASE = "https://api.github.com"
API_VERSION = "2022-11-28"
REQUEST_TIMEOUT = 20.0
USER_AGENT = "JARVIS-local-assistant"

MAX_RESULTS = 30
DEFAULT_RESULTS = 10

_WS_RE = re.compile(r"\s+")
_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/"
                      r"[A-Za-z0-9._-]{1,100}$")
_REPO_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/"
    r"([A-Za-z0-9._-]{1,100})(?:[/?#].*)?$", re.I)


# ── Errors ─────────────────────────────────────────────────────────────────
class GitHubError(RuntimeError):
    """Base error; the message is safe to show the user (no secrets)."""


class GitHubNotConfigured(GitHubError):
    """No GitHub token has been saved."""


class GitHubAuthError(GitHubError):
    """GitHub rejected the token (401)."""


class GitHubAPIError(GitHubError):
    def __init__(self, status: int, message: str, rate_limit: bool = False):
        self.status = int(status or 0)
        self.rate_limit = bool(rate_limit)
        super().__init__(message)


# ── Small helpers ──────────────────────────────────────────────────────────
def _clean(value, limit: int = 200) -> str:
    text = str(value or "").replace("\x00", "")
    text = _WS_RE.sub(" ", text).strip()
    return text[:max(1, int(limit))]


def _clamp_int(value, default: int, low: int, high: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _as_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _redact(text: str, token: str) -> str:
    out = str(text or "")
    if token:
        out = out.replace(token, "***")
    return out


def _header(resp, name: str) -> str:
    headers = getattr(resp, "headers", None)
    if headers is None:
        return ""
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return str(value)
        return ""
    try:
        getter = getattr(headers, "get", None)
        if callable(getter):
            value = getter(name)
            return "" if value is None else str(value)
    except Exception:
        pass
    return ""


def github_status() -> dict:
    token = str(config_manager.get_github_config().get("token") or "")
    return {"configured": bool(token)}


def not_configured_message() -> str:
    return ("GitHub is not set up yet: create a read-only personal access "
            "token on GitHub and save it as github_token in "
            "config/api_keys.json (or via config_manager.save_github_config). "
            "No scopes are needed for public data; add read-only repo and "
            "notifications access for private repositories.")


def parse_repo(value) -> str:
    """Normalise 'owner/repo' or a github.com URL; reject anything else."""
    text = _clean(value, 300)
    if not text:
        raise GitHubError("which GitHub repository? Pass repo as owner/name")
    if ":" in text and "://" in text:
        m = _REPO_URL_RE.match(text)
        if not m:
            raise GitHubError("that does not look like a GitHub repository URL")
        owner, repo = m.group(1), m.group(2)
    else:
        text = text.strip("/")
        if text.lower().endswith(".git"):
            text = text[:-4]
        if text.count("/") != 1:
            raise GitHubError("repository must be written as owner/name")
        owner, repo = text.split("/", 1)
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    candidate = f"{owner}/{repo}"
    if not _REPO_RE.match(candidate):
        raise GitHubError("that does not look like a GitHub owner/repository")
    if repo in (".", "..") or ".." in repo:
        raise GitHubError("that does not look like a GitHub owner/repository")
    return candidate


# ── HTTP ───────────────────────────────────────────────────────────────────
def _http(method: str, url: str, *, headers=None, params=None, json=None,
          timeout: Optional[float] = None):
    """HTTP seam (patched in tests). Uses httpx only."""
    if httpx is None:
        raise GitHubError("httpx is not installed, so GitHub is unavailable.")
    return httpx.request(method, url, headers=headers, params=params,
                         json=json, timeout=timeout or REQUEST_TIMEOUT,
                         follow_redirects=False)


def _request(method: str, path: str, params=None):
    conf = config_manager.get_github_config()
    token = str(conf.get("token") or "").strip()
    if not token:
        raise GitHubNotConfigured(not_configured_message())
    url = API_BASE + path
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    try:
        resp = _http(method, url, headers=headers, params=params, json=None,
                     timeout=REQUEST_TIMEOUT)
    except GitHubError:
        raise
    except Exception as e:
        raise GitHubError(f"GitHub request failed: {type(e).__name__}") from None
    try:
        status = int(getattr(resp, "status_code", 0) or 0)
    except (TypeError, ValueError):
        status = 0
    try:
        data = resp.json()
    except Exception:
        data = None
    if 200 <= status < 300:
        return data
    message = ""
    if isinstance(data, dict):
        message = _clean(data.get("message") or data.get("error") or "", 240)
    if not message:
        try:
            message = _clean(getattr(resp, "text", ""), 240)
        except Exception:
            message = ""
    message = _redact(message, token)
    remaining = _header(resp, "X-RateLimit-Remaining")
    rate_limited = (status == 429
                    or (status == 403 and (remaining == "0"
                        or "rate limit" in message.lower())))
    if status == 401:
        raise GitHubAuthError(
            "GitHub rejected the token (unauthorized). Check the saved "
            "github_token.")
    if rate_limited:
        raise GitHubAPIError(status or 403,
                             "GitHub rate limit reached; try again shortly.",
                             rate_limit=True)
    if status == 404:
        raise GitHubAPIError(
            404, "GitHub could not find that resource (or the token cannot "
                 "see it).")
    if status == 403:
        raise GitHubAPIError(
            403, message or "GitHub refused the request (forbidden).")
    raise GitHubAPIError(status or 500,
                         message or f"GitHub returned HTTP {status or 'error'}")


def _web_url(raw) -> str:
    text = str(raw or "").strip()
    api_prefix = "https://api.github.com/repos/"
    if text.startswith(api_prefix):
        rest = text[len(api_prefix):]
        return ("https://github.com/" + rest)[:400]
    if text.startswith("https://github.com/"):
        return text[:400]
    return ""


# ── Public read helpers ────────────────────────────────────────────────────
def get_user() -> dict:
    """The authenticated GitHub account."""
    data = _request("GET", "/user")
    if not isinstance(data, dict):
        raise GitHubError("GitHub returned an unexpected user response.")
    return {
        "login": _clean(data.get("login"), 80),
        "name": _clean(data.get("name"), 120),
        "url": _web_url(data.get("html_url")),
        "public_repos": _as_int(data.get("public_repos"), 0),
    }


def notifications(limit: int = DEFAULT_RESULTS,
                  include_read: bool = False) -> list[dict]:
    """Unread GitHub notifications, most recently updated first."""
    n = _clamp_int(limit, DEFAULT_RESULTS, 1, MAX_RESULTS)
    params = {
        "all": "true" if include_read else "false",
        "participating": "false",
        "per_page": n,
    }
    data = _request("GET", "/notifications", params=params)
    if not isinstance(data, list):
        raise GitHubError("GitHub returned an unexpected notifications "
                          "response.")
    rows: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        subject = item.get("subject") if isinstance(item.get("subject"), dict) else {}
        repo = item.get("repository") if isinstance(item.get("repository"), dict) else {}
        title = _clean(subject.get("title"), 160)
        if not title:
            continue
        rows.append({
            "id": _clean(item.get("id"), 64),
            "title": title,
            "type": _clean(subject.get("type"), 40),
            "repo": _clean(repo.get("full_name"), 120),
            "reason": _clean(item.get("reason"), 40),
            "updated": _clean(item.get("updated_at"), 40),
            "unread": bool(item.get("unread", True)),
            "url": _web_url(subject.get("url")),
        })
        if len(rows) >= n:
            break
    return rows


def assigned_issues(limit: int = DEFAULT_RESULTS) -> list[dict]:
    """Open issues and pull requests assigned to the authenticated user."""
    n = _clamp_int(limit, DEFAULT_RESULTS, 1, MAX_RESULTS)
    data = _request("GET", "/issues", params={
        "filter": "assigned",
        "state": "open",
        "sort": "updated",
        "direction": "desc",
        "per_page": n,
    })
    if not isinstance(data, list):
        raise GitHubError("GitHub returned an unexpected issues response.")
    rows: list[dict] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        title = _clean(item.get("title"), 180)
        if not title:
            continue
        repo = ""
        repository = item.get("repository")
        if isinstance(repository, dict) and repository.get("full_name"):
            repo = _clean(repository.get("full_name"), 120)
        if not repo:
            repo_url = str(item.get("repository_url") or "")
            prefix = API_BASE + "/repos/"
            if repo_url.startswith(prefix):
                repo = _clean(repo_url[len(prefix):], 120)
        labels_raw = item.get("labels") if isinstance(item.get("labels"), list) else []
        labels: list[str] = []
        for label in labels_raw[:12]:
            if isinstance(label, dict):
                name = _clean(label.get("name"), 40)
                if name:
                    labels.append(name)
            elif isinstance(label, str):
                name = _clean(label, 40)
                if name:
                    labels.append(name)
        rows.append({
            "number": _as_int(item.get("number"), 0),
            "title": title,
            "repo": repo,
            "state": _clean(item.get("state"), 20),
            "is_pr": "pull_request" in item,
            "draft": bool(item.get("draft")) if "pull_request" in item else False,
            "labels": labels[:6],
            "updated": _clean(item.get("updated_at"), 40),
            "url": _web_url(item.get("html_url")),
        })
        if len(rows) >= n:
            break
    return rows


def repo_summary(value) -> dict:
    """A repository's public metadata."""
    full = parse_repo(value)
    owner, name = full.split("/", 1)
    data = _request("GET", f"/repos/{owner}/{name}")
    if not isinstance(data, dict):
        raise GitHubError("GitHub returned an unexpected repository response.")
    return {
        "full_name": _clean(data.get("full_name") or full, 140),
        "description": _clean(data.get("description"), 300),
        "html_url": _web_url(data.get("html_url"))
                    or f"https://github.com/{full}",
        "private": bool(data.get("private")),
        "archived": bool(data.get("archived")),
        "default_branch": _clean(data.get("default_branch"), 80),
        "language": _clean(data.get("language"), 40),
        "stars": _as_int(data.get("stargazers_count"), 0),
        "forks": _as_int(data.get("forks_count"), 0),
        "open_issues": _as_int(data.get("open_issues_count"), 0),
        "pushed_at": _clean(data.get("pushed_at"), 40),
        "updated_at": _clean(data.get("updated_at"), 40),
    }


def workflow_runs(value, limit: int = DEFAULT_RESULTS) -> list[dict]:
    """Recent GitHub Actions runs for a repository."""
    full = parse_repo(value)
    owner, name = full.split("/", 1)
    n = _clamp_int(limit, DEFAULT_RESULTS, 1, MAX_RESULTS)
    data = _request("GET", f"/repos/{owner}/{name}/actions/runs",
                    params={"per_page": n})
    if not isinstance(data, dict):
        raise GitHubError("GitHub returned an unexpected Actions response.")
    runs = data.get("workflow_runs")
    if not isinstance(runs, list):
        raise GitHubError("GitHub returned an unexpected Actions response.")
    rows: list[dict] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        actor = run.get("triggering_actor") or run.get("actor")
        actor_login = (actor.get("login") if isinstance(actor, dict) else "")
        rows.append({
            "id": _clean(run.get("id"), 40),
            "name": _clean(run.get("name") or run.get("display_title"), 120),
            "run_number": _as_int(run.get("run_number"), 0),
            "status": _clean(run.get("status"), 40),
            "conclusion": _clean(run.get("conclusion"), 40),
            "branch": _clean(run.get("head_branch"), 100),
            "event": _clean(run.get("event"), 40),
            "actor": _clean(actor_login, 80),
            "updated": _clean(run.get("updated_at"), 40),
            "url": _web_url(run.get("html_url")),
        })
        if len(rows) >= n:
            break
    return rows
