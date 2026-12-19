"""GitHub App access for product repositories. Off by default (VDH_GITHUB_APP_ENABLED).

The App needs three repository permissions: Repository creation (write), Contents (write) and, for the optional
issue mirror, Issues (write). It does not need Administration: it cannot delete or reconfigure a repository.

  private key -> App JWT (RS256, under 10 minutes) -> installation token (1 hour) -> REST API and git over https

Identity: the App authenticates the push (`identity`, recorded as `pushed_as` in the release ledger). It is not the
author of the commits; that is product_repo.AUTHOR.

The private key is read from a file outside the repository. Tokens live in memory only, are registered with the
log redactor as soon as they exist, and reach git through its environment (see ProductRepo), never a URL.
Tested against mocks/fake_github.py only (L1); not yet run against github.com.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import httpx
import jwt

from vdh.config import Settings
from vdh.logs import SECRETS, redact_text
from vdh.release.product_repo import RepoError

API_URL, GIT_URL = "https://api.github.com", "https://github.com"
_REFRESH_MARGIN_S = 300  # a token this close to expiry is replaced before use
_MARKER = re.compile(r"<!-- vdh:(ISSUE-\d{4}) -->\s*\Z")  # last line only: issue text can quote anything
_FENCE = "~" * 12
_NAME = re.compile(r"[A-Za-z0-9._-]{1,100}")


class GitHubError(RepoError):
    """A GitHub failure. The message is redacted and safe to log."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(redact_text(message))
        self.status = status

    @property
    def transient(self) -> bool:
        return self.status is None or self.status == 429 or self.status >= 500


@dataclass(frozen=True)
class _Token:
    value: str
    expires_at: float


class GitHubApp:
    def __init__(self, *, client_id: str, installation_id: str, private_key: str, org: str, private: bool = True,
                 api_url: str = API_URL, git_url: str = GIT_URL, attempts: int = 3,
                 clock: Callable[[], float] = time.time, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client_id, self.installation_id, self.org, self.private = client_id, installation_id, org, private
        self._key = private_key
        SECRETS.add(private_key)
        self.api_url, self.git_url = api_url.rstrip("/"), git_url.rstrip("/")
        self.attempts, self._clock, self._sleep = attempts, clock, sleep
        self._tokens: dict[str | None, _Token] = {}
        self._lock = threading.Lock()
        self._mirror_lock = threading.Lock()

    @property
    def identity(self) -> str:
        return f"GitHub App {self.client_id}, installation {self.installation_id}"

    @property
    def remote_base(self) -> str:
        """The `base` remote for ProductRepo: each product is <remote_base>/<product_id>.git."""
        return f"{self.git_url}/{self.org}"

    # --- authentication -------------------------------------------------------------------------------
    def app_jwt(self) -> str:
        now = int(self._clock())
        try:
            # iat is backdated for clock drift; GitHub refuses an exp more than 10 minutes ahead.
            token = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self.client_id}, self._key, algorithm="RS256")
        except Exception as e:  # never chain: the cause could quote key material
            raise GitHubError(f"the GitHub App private key cannot sign a JWT ({type(e).__name__})", status=401) from None
        SECRETS.add(token)
        return token

    def token(self, repo: str | None = None, *, fresh: bool = False) -> str:
        """An installation token. With `repo`, it can only write that repository's contents."""
        with self._lock:
            have = self._tokens.get(repo)
            if have and not fresh and have.expires_at - self._clock() > _REFRESH_MARGIN_S:
                return have.value
            body = {"repositories": [repo], "permissions": {"contents": "write"}} if repo else {}
            r = self._send("POST", f"/app/installations/{self.installation_id}/access_tokens", self.app_jwt(), body)
            if r.status_code != 201:
                raise self._error("installation token refused", r)
            try:
                value = r.json()["token"]
                SECRETS.add(value)
                expires = datetime.fromisoformat(r.json()["expires_at"]).timestamp()
            except (ValueError, KeyError, TypeError):
                raise GitHubError("installation token response is not in the expected form", status=502) from None
            self._tokens[repo] = _Token(value, expires)
            return value

    # --- repositories ---------------------------------------------------------------------------------
    def ensure_repo(self, name: str) -> bool:
        """Create <org>/<name> if it does not exist. Returns True when this call created it.

        Each retry looks before it creates, so a create whose answer was lost is not repeated. A repository that
        already exists is used only if it is the organization's, writable and not public when it should be private.
        Unrelated content in it is never overwritten: pushes are not forced.
        """
        if not _NAME.fullmatch(name) or name in {".", ".."}:
            raise GitHubError(f"not a valid GitHub repository name: {name!r}", status=422)
        for attempt in range(1, self.attempts + 1):
            try:
                if self._repo_exists(name):
                    return False
                # auto_init stays off: an initial commit on the remote would reject our first push
                r = self._api("POST", f"/orgs/{self.org}/repos",
                              {"name": name, "private": self.private, "auto_init": False})
                if r.status_code == 201:
                    self._check_usable(name, r)
                    return True
                if r.status_code == 422:
                    if self._repo_exists(name):
                        return False  # created in between
                    raise self._error(f"cannot create {self.org}/{name}, and no such repository is visible to the App "
                                      "(it may exist without the App having access)", r)
                raise self._error(f"cannot create repository {self.org}/{name}", r)
            except GitHubError as e:
                if not e.transient or attempt == self.attempts:
                    raise
                self._sleep(attempt)
        raise AssertionError("unreachable")

    def _repo_exists(self, name: str) -> bool:
        r = self._api("GET", f"/repos/{self.org}/{name}")
        if r.status_code == 404:
            return False
        if r.status_code != 200:
            raise self._error(f"cannot read repository {self.org}/{name}", r)
        self._check_usable(name, r)
        return True

    def _check_usable(self, name: str, r: httpx.Response) -> None:
        try:
            d = r.json()
            full, private, archived = str(d["full_name"]), d["private"], d.get("archived") or d.get("disabled")
        except (ValueError, KeyError, TypeError, AttributeError):
            raise GitHubError(f"unexpected repository answer for {self.org}/{name}", status=422) from None
        why = None
        if full.lower() != f"{self.org}/{name}".lower():
            why = f"GitHub answered with {full}"
        elif archived:
            why = "it is archived or disabled"
        elif self.private and private is not True:
            why = "it is public, and product repositories are configured as private"
        if why:
            raise GitHubError(f"repository {self.org}/{name} is refused: {why}", status=422)

    # --- issue mirror (optional) ------------------------------------------------------------------------
    def mirror_issues(self, name: str, issues_dir: Path) -> int:
        """Copy local issue files that GitHub does not have yet; returns how many were created.

        The files stay the source of truth and are only read. Each copy ends with a marker naming its file. What
        GitHub has is listed first on every call, and a failed create is never retried blind, so a create whose
        answer was lost is found by the next call instead of being repeated. Titles, text and state are not synced
        after creation.
        """
        with self._mirror_lock:
            have: set[str] = set()
            path = f"/repos/{self.org}/{name}/issues"
            page = 1
            while True:
                r = self._api("GET", f"{path}?state=all&per_page=100&page={page}")
                if r.status_code != 200:
                    raise self._error("cannot list issues", r)
                rows = r.json()
                have |= {m.group(1) for row in rows if (m := _MARKER.search(row.get("body") or ""))}
                if len(rows) < 100:
                    break
                page += 1
            made = 0
            for f in sorted(issues_dir.glob("ISSUE-*.md")):
                if f.stem in have:
                    continue
                text = redact_text(f.read_text())
                title = text.splitlines()[0].lstrip("# ")[:200] if text.strip() else f.stem
                # fenced, so client text cannot mention people or render as markup
                body = f"{_FENCE}\n{text[:60000]}\n{_FENCE}\n\nSource: issues/{f.name}\n<!-- vdh:{f.stem} -->"
                r = self._api("POST", path, {"title": title, "body": body})
                if r.status_code != 201:
                    raise self._error(f"cannot create the copy of {f.stem}", r)
                made += 1
            return made

    # --- http -----------------------------------------------------------------------------------------
    def _api(self, method: str, path: str, body: dict[str, Any] | None = None) -> httpx.Response:
        r = self._send(method, path, self.token(), body)
        if r.status_code == 401:  # expired or revoked early: one new token, one more try
            r = self._send(method, path, self.token(fresh=True), body)
        return r

    def _send(self, method: str, path: str, bearer: str, body: dict[str, Any] | None) -> httpx.Response:
        try:
            return httpx.request(method, self.api_url + path, json=body, timeout=20, headers={
                "Authorization": f"Bearer {bearer}", "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28"})
        except httpx.HTTPError as e:
            raise GitHubError(f"GitHub API unreachable: {method} {path}: {type(e).__name__}") from None

    @staticmethod
    def _error(what: str, r: httpx.Response) -> GitHubError:
        try:
            detail = str(r.json().get("message", ""))
        except (ValueError, AttributeError):
            detail = ""
        return GitHubError(f"{what}: HTTP {r.status_code} {redact_text(detail)[:200]}".rstrip(), status=r.status_code)


def github_app_from_settings(s: Settings) -> GitHubApp | None:
    """The configured App, or None when the mode is off. Incomplete settings fail at start-up, not at release."""
    if not s.vdh_github_app_enabled:
        return None
    need = {"VDH_GITHUB_ORG": s.vdh_github_org, "VDH_GITHUB_APP_CLIENT_ID": s.vdh_github_app_client_id,
            "VDH_GITHUB_INSTALLATION_ID": s.vdh_github_installation_id,
            "VDH_GITHUB_PRIVATE_KEY_PATH": s.vdh_github_private_key_path}
    missing = [k for k, v in need.items() if not v or v == Path()]  # an empty path setting parses as "."
    if missing:
        raise ValueError(f"VDH_GITHUB_APP_ENABLED is set but these are not: {', '.join(missing)}")
    path = Path(s.vdh_github_private_key_path).expanduser()  # type: ignore[arg-type]
    try:
        if path.stat().st_mode & 0o077:
            raise ValueError("the GitHub App private key file is readable by other users; run chmod 600 on it")
        key = path.read_text()
    except OSError as e:
        raise ValueError(f"cannot read VDH_GITHUB_PRIVATE_KEY_PATH ({type(e).__name__})") from None
    app = GitHubApp(client_id=s.vdh_github_app_client_id, installation_id=s.vdh_github_installation_id,  # type: ignore[arg-type]
                    private_key=key, org=s.vdh_github_org, private=s.vdh_github_repo_private)  # type: ignore[arg-type]
    try:
        app.app_jwt()
    except GitHubError as e:
        raise ValueError(str(e)) from None
    return app
