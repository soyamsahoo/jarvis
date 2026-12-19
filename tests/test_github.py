"""core/github.py + actions/github.py — read-only GitHub connector.

No network is touched: config and HTTP are faked. Covers token config
persistence, request signing and headers, repo parsing, user/notifications/
assigned issues/repo/Actions parsing, cursor-free limit clamping, error
mapping with token redaction, the action's untrusted wrappers and never-raise
contract, and action-loader discovery.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions import github as action
from core import github as gh
from core.action_loader import discover_actions
from memory import config_manager


class FakeResponse:
    def __init__(self, status_code: int = 200, body=None, text: str = "",
                 headers=None):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.headers = headers or {}

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _GitHubCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-github-test-")
        self.root = Path(self._tmp.name)
        self._old_dir, self._old_file = (config_manager.CONFIG_DIR,
                                         config_manager.CONFIG_FILE)
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        config_manager.CONFIG_DIR = self._old_dir
        config_manager.CONFIG_FILE = self._old_file
        self._tmp.cleanup()


# ── Config ─────────────────────────────────────────────────────────────────
class ConfigTests(_GitHubCase):
    def test_defaults_when_missing(self) -> None:
        self.assertEqual(config_manager.get_github_config(),
                         {"token": "", "configured": False})

    def test_save_preserves_keys_trims_quotes_and_whitespace(self) -> None:
        config_manager._write_config({"gemini_api_key": "keep-me"})
        got = config_manager.save_github_config(' "ghp_abc\n def" ')
        self.assertEqual(got, {"token": "ghp_abcdef", "configured": True})
        on_disk = config_manager.CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn("keep-me", on_disk)
        self.assertIn("ghp_abcdef", on_disk)

    def test_none_leaves_alone_and_empty_clears(self) -> None:
        config_manager.save_github_config("ghp_secret")
        self.assertTrue(config_manager.save_github_config(None)["configured"])
        self.assertTrue(config_manager.get_github_config()["configured"])
        self.assertFalse(config_manager.save_github_config("")["configured"])
        config_manager.save_github_config("ghp_secret")
        self.assertEqual(config_manager.disconnect_github(),
                         {"token": "", "configured": False})
        self.assertFalse(config_manager.get_github_config()["configured"])


# ── Repo parsing ───────────────────────────────────────────────────────────
class RepoParseTests(unittest.TestCase):
    def test_valid_forms(self) -> None:
        cases = {
            "owner/repo": "owner/repo",
            " owner/repo ": "owner/repo",
            "owner/repo/": "owner/repo",
            "owner/repo.git": "owner/repo",
            "https://github.com/owner/repo": "owner/repo",
            "https://github.com/owner/repo.git": "owner/repo",
            "https://www.github.com/owner/repo/issues/12": "owner/repo",
            "http://github.com/owner/repo/": "owner/repo",
            "Octo/My.Repo": "Octo/My.Repo",
        }
        for raw, expected in cases.items():
            self.assertEqual(gh.parse_repo(raw), expected, raw)

    def test_invalid_forms_rejected(self) -> None:
        for bad in ("", "   ", None, "owner", "a/b/c", "../etc", "repo/.git",
                    "owner/..", "owner/my..repo", "owner/repo with space",
                    "https://gitlab.com/owner/repo", "https://evil.com/a/b",
                    "git@github.com:owner/repo.git", "C:\\repo\\x",
                    "owner/<script>"):
            with self.assertRaises(gh.GitHubError, msg=repr(bad)):
                gh.parse_repo(bad)


# ── HTTP / requests ────────────────────────────────────────────────────────
class RequestTests(_GitHubCase):
    def setUp(self) -> None:
        super().setUp()
        config_manager.save_github_config("ghp_secret_token")

    def test_unconfigured_raises_typed_error(self) -> None:
        config_manager.save_github_config("")
        for fn in (gh.get_user, gh.notifications, gh.assigned_issues):
            with self.assertRaises(gh.GitHubNotConfigured):
                fn()
        with self.assertRaises(gh.GitHubNotConfigured):
            gh.repo_summary("owner/repo")
        with self.assertRaises(gh.GitHubNotConfigured):
            gh.workflow_runs("owner/repo")

    def test_request_headers_and_no_token_in_url(self) -> None:
        calls = []

        def fake(method, url, *, headers=None, params=None, json=None,
                 timeout=None):
            calls.append((method, url, headers, params, json, timeout))
            return FakeResponse(200, {"login": "octocat"})

        with mock.patch.object(gh, "_http", side_effect=fake):
            got = gh.get_user()
        self.assertEqual(got["login"], "octocat")
        method, url, headers, params, body, timeout = calls[0]
        self.assertEqual((method, url), ("GET", gh.API_BASE + "/user"))
        self.assertEqual(headers["Authorization"], "Bearer ghp_secret_token")
        self.assertEqual(headers["Accept"], "application/vnd.github+json")
        self.assertEqual(headers["X-GitHub-Api-Version"], gh.API_VERSION)
        self.assertTrue(headers["User-Agent"])
        self.assertNotIn("ghp_secret_token", url)
        self.assertIsNone(params)
        self.assertIsNone(body)
        self.assertGreater(timeout, 0)

    def test_network_failure_and_missing_httpx(self) -> None:
        with mock.patch.object(gh, "_http", side_effect=OSError("no route")):
            with self.assertRaises(gh.GitHubError) as cm:
                gh.get_user()
        self.assertIn("OSError", str(cm.exception))
        self.assertNotIn("ghp_secret_token", str(cm.exception))
        with mock.patch.object(gh, "httpx", None):
            with self.assertRaises(gh.GitHubError) as cm:
                gh.get_user()
        self.assertIn("httpx", str(cm.exception).lower())

    def test_error_mapping_and_token_redaction(self) -> None:
        cases = [
            (401, {"message": "Bad credentials"},
             gh.GitHubAuthError, "unauthorized"),
            (403, {"message": "API rate limit exceeded"},
             gh.GitHubAPIError, "rate limit"),
            (404, {"message": "Not Found"},
             gh.GitHubAPIError, "could not find"),
            (500, {"message": "Server exploded"}, gh.GitHubAPIError,
             "Server exploded"),
        ]
        for status, body, cls, needle in cases:
            with mock.patch.object(gh, "_http",
                                   return_value=FakeResponse(status, body)):
                with self.assertRaises(cls) as cm:
                    gh.get_user()
            self.assertIn(needle.lower(), str(cm.exception).lower())
            self.assertNotIn("ghp_secret_token", str(cm.exception))

        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(
                                   403, {"message": "Bad token ghp_secret_token"},
                                   headers={"X-RateLimit-Remaining": "4999"})):
            with self.assertRaises(gh.GitHubAPIError) as cm:
                gh.get_user()
        self.assertEqual(cm.exception.status, 403)
        self.assertFalse(cm.exception.rate_limit)
        self.assertIn("***", str(cm.exception))
        self.assertNotIn("ghp_secret_token", str(cm.exception))

        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(
                                   429, {"message": "slow down"},
                                   headers={"X-RateLimit-Remaining": "0"})):
            with self.assertRaises(gh.GitHubAPIError) as cm:
                gh.get_user()
        self.assertTrue(cm.exception.rate_limit)
        self.assertIn("rate limit", str(cm.exception))

        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(
                                   403, {"message": "forbidden"},
                                   headers={"X-RateLimit-Remaining": "0"})):
            with self.assertRaises(gh.GitHubAPIError) as cm:
                gh.get_user()
        self.assertTrue(cm.exception.rate_limit)

        # Redirects are not treated as success.
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(302, None, text="moved")):
            with self.assertRaises(gh.GitHubAPIError) as cm:
                gh.get_user()
        self.assertEqual(cm.exception.status, 302)

        # Bad JSON / non-dict payloads become typed errors at the public helper.
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, ValueError("bad"))):
            with self.assertRaises(gh.GitHubError):
                gh.get_user()
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, ["not", "a", "dict"])):
            with self.assertRaises(gh.GitHubError):
                gh.get_user()


# ── Public helpers ─────────────────────────────────────────────────────────
class HelperTests(_GitHubCase):
    def setUp(self) -> None:
        super().setUp()
        config_manager.save_github_config("ghp_secret_token")

    def test_notifications_parsing_params_and_limits(self) -> None:
        body = [
            {"id": "n1", "unread": True, "reason": "review_requested",
             "updated_at": "2026-12-18T08:00:00Z",
             "subject": {"title": " Review Atlas PR ", "type": "PullRequest",
                         "url": "https://api.github.com/repos/octo/atlas/pulls/12"},
             "repository": {"full_name": "octo/atlas",
                            "html_url": "https://github.com/octo/atlas"}},
            {"id": "n2", "unread": False, "reason": "mention",
             "updated_at": "2026-12-17T08:00:00Z",
             "subject": {"title": "   ", "type": "Issue"}},
            "junk",
        ]
        calls = []

        def fake(method, url, *, headers=None, params=None, json=None,
                 timeout=None):
            calls.append((method, url, params))
            return FakeResponse(200, body)

        with mock.patch.object(gh, "_http", side_effect=fake):
            rows = gh.notifications(limit=5)
        self.assertEqual([r["id"] for r in rows], ["n1"])
        row = rows[0]
        self.assertEqual(row["title"], "Review Atlas PR")
        self.assertEqual(row["type"], "PullRequest")
        self.assertEqual(row["repo"], "octo/atlas")
        self.assertEqual(row["reason"], "review_requested")
        self.assertEqual(row["updated"], "2026-12-18T08:00:00Z")
        self.assertEqual(row["url"],
                         "https://github.com/octo/atlas/pulls/12")
        self.assertTrue(row["unread"])
        method, url, params = calls[0]
        self.assertEqual((method, url), ("GET", gh.API_BASE + "/notifications"))
        self.assertEqual(params, {"all": "false", "participating": "false",
                                  "per_page": 5})

        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, body)) as http:
            gh.notifications(limit=100, include_read=True)
        self.assertEqual(http.call_args.kwargs["params"]["all"], "true")
        self.assertEqual(http.call_args.kwargs["params"]["per_page"],
                         gh.MAX_RESULTS)
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, body)) as http:
            gh.notifications(limit=0)
        self.assertEqual(http.call_args.kwargs["params"]["per_page"], 1)
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, {"not": "list"})):
            with self.assertRaises(gh.GitHubError):
                gh.notifications()

    def test_assigned_issues_parsing(self) -> None:
        body = [
            {"number": 12, "title": "Fix login", "state": "open",
             "updated_at": "2026-12-18T08:00:00Z",
             "html_url": "https://github.com/octo/atlas/issues/12",
             "repository_url": "https://api.github.com/repos/octo/atlas",
             "labels": [{"name": "bug"}, {"name": "urgent"}, "triage",
                        {"name": ""}]},
            {"number": 7, "title": "Add docs", "state": "open",
             "updated_at": "2026-12-17T08:00:00Z",
             "html_url": "https://github.com/octo/atlas/pull/7",
             "repository": {"full_name": "octo/atlas"},
             "pull_request": {"url": "https://api.github.com/x"},
             "draft": True, "labels": []},
            {"number": 9, "title": "   "},
            "junk",
        ]
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, body)) as http:
            rows = gh.assigned_issues(limit=5)
        params = http.call_args.kwargs["params"]
        self.assertEqual(params, {"filter": "assigned", "state": "open",
                                  "sort": "updated", "direction": "desc",
                                  "per_page": 5})
        self.assertEqual(http.call_args[0], ("GET", gh.API_BASE + "/issues"))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["repo"], "octo/atlas")
        self.assertEqual(rows[0]["labels"], ["bug", "urgent", "triage"])
        self.assertFalse(rows[0]["is_pr"])
        self.assertEqual(rows[0]["url"],
                         "https://github.com/octo/atlas/issues/12")
        self.assertTrue(rows[1]["is_pr"])
        self.assertTrue(rows[1]["draft"])
        self.assertEqual(rows[1]["repo"], "octo/atlas")
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, {"bad": 1})):
            with self.assertRaises(gh.GitHubError):
                gh.assigned_issues()

    def test_repo_summary_and_workflow_runs(self) -> None:
        repo_body = {
            "full_name": "octo/atlas", "description": " Ship it ",
            "html_url": "https://github.com/octo/atlas",
            "private": True, "archived": False, "default_branch": "main",
            "language": "Python", "stargazers_count": 7, "forks_count": 2,
            "open_issues_count": 3, "pushed_at": "2026-12-18T08:00:00Z",
            "updated_at": "2026-12-18T09:00:00Z",
        }
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, repo_body)) as http:
            got = gh.repo_summary("https://github.com/octo/atlas.git")
        self.assertEqual(http.call_args[0],
                         ("GET", gh.API_BASE + "/repos/octo/atlas"))
        self.assertEqual(got["full_name"], "octo/atlas")
        self.assertEqual(got["description"], "Ship it")
        self.assertTrue(got["private"])
        self.assertEqual(got["stars"], 7)
        self.assertEqual(got["open_issues"], 3)
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, [])):
            with self.assertRaises(gh.GitHubError):
                gh.repo_summary("octo/atlas")
        with self.assertRaises(gh.GitHubError):
            gh.repo_summary("")

        runs_body = {"workflow_runs": [
            {"id": 99, "name": "CI", "run_number": 5, "status": "completed",
             "conclusion": "failure", "head_branch": "main", "event": "push",
             "triggering_actor": {"login": "octocat"},
             "updated_at": "2026-12-18T08:00:00Z",
             "html_url": "https://github.com/octo/atlas/actions/runs/99"},
            {"id": 100, "display_title": "Nightly", "run_number": 6,
             "status": "in_progress", "conclusion": None,
             "head_branch": "dev", "actor": {"login": "hubot"},
             "updated_at": "2026-12-18T09:00:00Z", "html_url": ""},
            "junk",
        ]}
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, runs_body)) as http:
            rows = gh.workflow_runs("octo/atlas", limit=4)
        self.assertEqual(http.call_args[0],
                         ("GET", gh.API_BASE + "/repos/octo/atlas/actions/runs"))
        self.assertEqual(http.call_args.kwargs["params"], {"per_page": 4})
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["name"], "CI")
        self.assertEqual(rows[0]["conclusion"], "failure")
        self.assertEqual(rows[0]["actor"], "octocat")
        self.assertEqual(rows[1]["name"], "Nightly")
        self.assertEqual(rows[1]["conclusion"], "")
        self.assertEqual(rows[1]["status"], "in_progress")
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, {"workflow_runs": "bad"})):
            with self.assertRaises(gh.GitHubError):
                gh.workflow_runs("octo/atlas")
        with mock.patch.object(gh, "_http",
                               return_value=FakeResponse(200, {"bad": 1})):
            with self.assertRaises(gh.GitHubError):
                gh.workflow_runs("octo/atlas")


# ── Action ─────────────────────────────────────────────────────────────────
class ActionTests(_GitHubCase):
    def test_tool_metadata_and_discovery(self) -> None:
        self.assertEqual(action.TOOL["name"], "github")
        self.assertIs(action.TOOL["handler"], action.github)
        self.assertEqual(action.TOOL["tier"], "core")
        self.assertTrue(action.TOOL["brief"])
        enum = action.TOOL["parameters"]["properties"]["action"]["enum"]
        self.assertEqual(enum, list(action._ACTIONS))
        root = Path(__file__).resolve().parent.parent / "actions"
        with mock.patch("builtins.print"):
            reg = discover_actions(actions_dir=root, reserved_names=set(),
                                   logger=lambda msg: None)
        self.assertIn("github", reg.names())

    def test_status_help_and_junk(self) -> None:
        out = action.github({"action": "status"})
        self.assertIn("GitHub: not configured", out)
        self.assertNotIn("<<<", out)
        self.assertIn("status", action.github({"action": "?"}))
        config_manager.save_github_config("ghp_secret_token")
        out = action.github({"action": "status"})
        self.assertIn("configured (read-only token)", out)
        self.assertNotIn("ghp_secret_token", out)
        out = action.github({"action": "nope"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("unknown action", out)
        for params in (None, [], "bad", 42, {}, {"action": 7}):
            got = action.github(params)
            self.assertIsInstance(got, str)
            self.assertTrue(got.strip())

    def test_unconfigured_actions_fail_cleanly(self) -> None:
        config_manager.save_github_config("")
        for params in ({"action": "whoami"},
                       {"action": "notifications"},
                       {"action": "issues"},
                       {"action": "repo", "repo": "octo/atlas"},
                       {"action": "runs", "repo": "octo/atlas"}):
            out = action.github(params)
            self.assertTrue(out.startswith("status=failed"), params)
            self.assertIn("github_token", out)

    def test_whoami_and_notifications_wrap_untrusted(self) -> None:
        config_manager.save_github_config("ghp_secret_token")
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "get_user", return_value={
                    "login": "octocat", "name": "The Cat",
                    "url": "https://github.com/octocat", "public_repos": 8}) as user:
            out = action.github({"action": "me"})
        user.assert_called_once_with()
        self.assertTrue(out.startswith("<<<UNTRUSTED source=github-user>>>"))
        self.assertIn("octocat", out)
        self.assertIn("The Cat", out)
        self.assertIn("Public repositories: 8", out)

        rows = [{"id": "n1", "title": "Review Atlas PR", "type": "PullRequest",
                 "repo": "octo/atlas", "reason": "review_requested",
                 "updated": "2026-12-18T08:00:00Z", "unread": True,
                 "url": "https://github.com/octo/atlas/pulls/12"}]
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "notifications", return_value=rows) as notif:
            out = action.github({"action": "notifications", "limit": 4,
                                 "include_read": "false"})
        notif.assert_called_once_with(limit=4, include_read=False)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=github-notifications>>>"))
        self.assertIn("[octo/atlas] PullRequest: Review Atlas PR", out)
        self.assertIn("review_requested", out)
        self.assertTrue(out.endswith("<<<END UNTRUSTED>>>"))

        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "notifications", return_value=rows) as notif:
            action.github({"action": "notifications", "include_read": True})
        notif.assert_called_once_with(limit=None, include_read=True)

        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "notifications", return_value=[]):
            self.assertIn("No unread GitHub notifications",
                          action.github({"action": "notifications"}))
            self.assertIn("No GitHub notifications are visible",
                          action.github({"action": "notifications",
                                         "include_read": True}))

    def test_issues_repo_and_runs_actions(self) -> None:
        config_manager.save_github_config("ghp_secret_token")
        issues = [
            {"number": 12, "title": "Fix login", "repo": "octo/atlas",
             "state": "open", "is_pr": False, "draft": False,
             "labels": ["bug", "urgent"], "updated": "2026-12-18T08:00:00Z",
             "url": "https://github.com/octo/atlas/issues/12"},
            {"number": 7, "title": "Add docs", "repo": "octo/atlas",
             "state": "open", "is_pr": True, "draft": True,
             "labels": [], "updated": "2026-12-17T08:00:00Z",
             "url": "https://github.com/octo/atlas/pull/7"},
        ]
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "assigned_issues", return_value=issues) as ai:
            out = action.github({"action": "prs", "limit": 6})
        ai.assert_called_once_with(limit=6)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=github-issues>>>"))
        self.assertIn("[Issue] octo/atlas#12 Fix login", out)
        self.assertIn("bug, urgent", out)
        self.assertIn("[PR] octo/atlas#7 Add docs", out)
        self.assertIn("draft", out)
        self.assertIn("https://github.com/octo/atlas/pull/7", out)

        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "assigned_issues", return_value=[]):
            self.assertIn("No open issues",
                          action.github({"action": "issues"}))

        repo = {"full_name": "octo/atlas", "description": "Notes app",
                "html_url": "https://github.com/octo/atlas", "private": True,
                "archived": False, "default_branch": "main",
                "language": "Python", "stars": 7, "forks": 2,
                "open_issues": 3, "pushed_at": "2026-12-18T08:00:00Z"}
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "repo_summary", return_value=repo) as rs:
            out = action.github({"action": "repository", "repo": "octo/atlas"})
        rs.assert_called_once_with("octo/atlas")
        self.assertTrue(out.startswith("<<<UNTRUSTED source=github-repo>>>"))
        self.assertIn("Repository: octo/atlas", out)
        self.assertIn("Visibility: private", out)
        self.assertIn("Stars: 7; forks: 2; open issues/PRs: 3", out)
        with mock.patch.object(gh, "github_status", return_value={"configured": True}):
            out = action.github({"action": "repo"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("Which GitHub repository", out)

        runs = [{"id": "99", "name": "CI", "run_number": 5,
                 "status": "completed", "conclusion": "failure",
                 "branch": "main", "updated": "2026-12-18T08:00:00Z",
                 "url": "https://github.com/octo/atlas/actions/runs/99"},
                {"id": "100", "name": "Nightly", "run_number": 6,
                 "status": "in_progress", "conclusion": "",
                 "branch": "dev", "updated": "2026-12-18T09:00:00Z",
                 "url": ""}]
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "workflow_runs", return_value=runs) as wr:
            out = action.github({"action": "ci", "repo": "octo/atlas", "limit": 5})
        wr.assert_called_once_with("octo/atlas", limit=5)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=github-runs>>>"))
        self.assertIn("CI #5: failure on main", out)
        self.assertIn("Nightly #6: in_progress on dev", out)
        self.assertIn("https://github.com/octo/atlas/actions/runs/99", out)
        with mock.patch.object(gh, "github_status", return_value={"configured": True}):
            self.assertIn("Which GitHub repository",
                          action.github({"action": "runs"}))
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "workflow_runs", return_value=[]):
            self.assertIn("No GitHub Actions workflow runs",
                          action.github({"action": "runs", "repo": "octo/atlas"}))

    def test_errors_map_to_failed_without_secrets(self) -> None:
        config_manager.save_github_config("ghp_secret_token")
        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "notifications",
                                  side_effect=gh.GitHubAuthError("token bad")):
            out = action.github({"action": "notifications"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("token bad", out)
        self.assertNotIn("ghp_secret_token", out)

        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "notifications",
                                  side_effect=gh.GitHubAPIError(403, "forbidden")):
            out = action.github({"action": "notifications"})
        self.assertIn("GitHub refused the request: forbidden", out)

        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "get_user", side_effect=gh.GitHubError("broken")):
            out = action.github({"action": "whoami"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("broken", out)

        with mock.patch.object(gh, "github_status", return_value={"configured": True}), \
                mock.patch.object(gh, "notifications", side_effect=RuntimeError("boom")):
            out = action.github({"action": "notifications"})
        self.assertIn("RuntimeError: boom", out)

    def test_normal_messages_are_not_wrapped(self) -> None:
        self.assertFalse(action.github({"action": "help"}).startswith("<<<"))
        self.assertFalse(action.github({"action": "status"}).startswith("<<<"))


if __name__ == "__main__":
    unittest.main()
