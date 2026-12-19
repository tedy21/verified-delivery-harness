"""Product repositories made by the harness (Final 3 "Build and traceability"; Final 2 "Built inside the sandbox").

Each product gets its own git repository under <home>/products/<id>/repo, with the harness as author.
Every commit message names its issue and its Sim Hours run (trailers `Issue:` and `Run:`); commits
without both are refused. Issues are files (issues/ISSUE-NNNN.md) inside the product repository.

Push target (docs/BLOCKERS.md D17: the SIMHOURS_GIT_REMOTE format is not documented):
  mode "single": the remote is one repository; each product is pushed to branch `product/<id>`.
  mode "base":   the remote is a base URL; each product is pushed to `<remote>/<id>.git`.
A push is verified with `git ls-remote`: a release counts as pushed only when the remote shows the commit.
Credentials are never written to the repository or logs. Without `token`, they come from the remote URL given by
the environment or git's own credential configuration, and remote URLs are redacted when recorded. With `token`
(GitHub App mode, release/github_app.py), git gets the token from its environment through an askpass helper and
reads no user or system git configuration, so a personal login stored on the machine is never used.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from vdh.logs import redact_text

# Author and committer of every product commit. This is the harness, not the GitHub App: in App mode the App only
# authenticates the push, and GitHub does not show these commits as written by the App.
AUTHOR = ("vdh-harness", "vdh-harness@users.noreply.local")
_TRAILERS = (re.compile(r"^Issue: ISSUE-\d{4}$", re.M), re.compile(r"^Run: \S+$", re.M))


# Answers git's two prompts. The token itself is only in the environment of the git process.
_ASKPASS = """#!/bin/sh
case "$1" in Username*) echo x-access-token ;; *) printf '%s\\n' "$VDH_GIT_TOKEN" ;; esac
"""


log = logging.getLogger("vdh.release.repo")


class RepoError(Exception):
    pass


def redact(url: str) -> str:
    return re.sub(r"//[^/@]*@", "//[REDACTED]@", url)


def _one_line(text: str) -> str:
    """Client text in a commit message must not be able to add lines that look like trailers."""
    return " ".join(text.split())


def url_identity(url: str) -> str:
    """What authenticates a push made without an App token."""
    if re.match(r"https?://[^/@]+@", url):
        return "credentials in the remote URL"
    return "this machine's git configuration" if "://" in url or re.match(r"[^/]+@[^/]+:", url) else "local path"


def _isolated_env() -> dict[str, str]:
    """The environment without the user's or system's git configuration (logins, signing keys, hooks, aliases)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") or k.startswith("GIT_SSL_")}
    return {**env, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _token_env(token: str, askpass: Path) -> dict[str, str]:
    """An environment in which git can authenticate only with `token`."""
    askpass.write_text(_ASKPASS)
    askpass.chmod(0o700)
    env = _isolated_env()
    # no stored helpers, no url rewriting, no hooks, no redirect that could carry the token to another host
    config = {"credential.helper": "", "core.hooksPath": os.devnull, "http.followRedirects": "false"}
    env.update({"GIT_CONFIG_COUNT": str(len(config)), "GIT_ASKPASS": str(askpass), "VDH_GIT_TOKEN": token})
    for i, (k, v) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


@dataclass(frozen=True)
class PushResult:
    remote: str  # redacted
    ref: str
    commit: str
    verified: bool
    error: str | None = None
    pushed_as: str = ""  # what authenticated the push


class ProductRepo:
    def __init__(self, path: Path, product_id: str) -> None:
        self.path = Path(path)
        self.product_id = product_id

    def _git(self, *args: str, check: bool = True, timeout: float = 60, token: str | None = None) -> str:
        if token is not None:
            with tempfile.TemporaryDirectory(prefix="vdh-git-") as d:
                return self._run(_token_env(token, Path(d) / "askpass"), args, check, timeout)
        # only a push to SIMHOURS_GIT_REMOTE may need credentials configured on the machine
        network = args[0] in ("push", "ls-remote")
        return self._run(dict(os.environ) if network else _isolated_env(), args, check, timeout)

    def _run(self, base: dict[str, str], args: tuple[str, ...], check: bool, timeout: float) -> str:
        env = {**base, "GIT_AUTHOR_NAME": AUTHOR[0], "GIT_AUTHOR_EMAIL": AUTHOR[1],
               "GIT_COMMITTER_NAME": AUTHOR[0], "GIT_COMMITTER_EMAIL": AUTHOR[1], "GIT_TERMINAL_PROMPT": "0"}
        r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, text=True, env=env,
                           timeout=timeout)
        if check and r.returncode != 0:
            raise RepoError(f"git {args[0]} failed: {redact_text(redact(r.stderr.strip()))[:300]}")
        return r.stdout.strip()

    def init(self) -> None:
        self.path.mkdir(parents=True, exist_ok=True)
        if not (self.path / ".git").exists():
            self._git("init", "-q", "-b", "main")

    # --- issues ---------------------------------------------------------------------------------------
    def open_issue(self, title: str, body: str, *, run_id: str | None) -> str:
        d = self.path / "issues"
        d.mkdir(parents=True, exist_ok=True)
        n = 1 + max((int(m.group(1)) for p in d.glob("ISSUE-*.md") if (m := re.match(r"ISSUE-(\d{4})", p.name))),
                    default=0)
        issue = f"ISSUE-{n:04d}"
        (d / f"{issue}.md").write_text(f"# {issue}: {title}\n\nstatus: open\nrun: {run_id or '-'}\n\n{body}\n")
        return issue

    def close_issue(self, issue: str, resolution: str) -> None:
        p = self.path / "issues" / f"{issue}.md"
        text = p.read_text().replace("status: open", "status: closed", 1)
        p.write_text(text + f"\n## Resolution\n\n{resolution}\n")

    # --- commits --------------------------------------------------------------------------------------
    def commit(self, subject: str, *, issue: str, run_id: str, body: str = "",
               trailers: dict[str, str] | None = None) -> str:
        extra = "".join(f"{k}: {_one_line(v)}\n" for k, v in (trailers or {}).items())
        msg = f"{_one_line(subject)}\n\n{_one_line(body)}\n\nIssue: {issue}\nRun: {run_id}\n{extra}".replace("\n\n\n", "\n\n")
        if not all(t.search(msg) for t in _TRAILERS):
            raise RepoError("a commit must name its issue (ISSUE-NNNN) and its run")
        self._git("add", "-A")
        self._git("commit", "-q", "--allow-empty", "-m", msg)
        return self.head()

    def head(self) -> str:
        return self._git("rev-parse", "HEAD")

    # --- push -----------------------------------------------------------------------------------------
    def target(self, remote: str, mode: Literal["single", "base"]) -> tuple[str, str]:
        if mode == "base":
            return f"{remote.rstrip('/')}/{self.product_id}.git", "refs/heads/main"
        return remote, f"refs/heads/product/{self.product_id}"

    def push(self, remote: str, mode: Literal["single", "base"] = "single", attempts: int = 3, *,
             token: Callable[[bool], str] | None = None, pushed_as: str | None = None) -> PushResult:
        """Push HEAD and confirm it with ls-remote; both are tried again on failure.

        `token(fresh)` supplies a credential per attempt; `fresh` is True after a failure, so a token that expired
        or was revoked is replaced.
        """
        url, ref = self.target(remote, mode)
        commit, err = self.head(), None
        who = pushed_as or url_identity(url)
        if token is None and who.startswith("this machine") and re.search(r"[/@]github\.com[:/]", url):
            log.warning("push to github.com uses this machine's git login, which may be a personal account",
                        extra={"remote": redact(url)})
        for attempt in range(attempts):
            try:
                if token is not None and attempt:
                    time.sleep(attempt)
                cred = token(attempt > 0) if token is not None else None
                self._git("push", "-q", url, f"HEAD:{ref}", timeout=120, token=cred)
                seen = self._git("ls-remote", url, ref, timeout=60, token=cred).split()
                if seen and seen[0] == commit:
                    return PushResult(redact(url), ref, commit, True, pushed_as=who)
                err = f"the remote shows {seen[0][:12] if seen else 'nothing'} at {ref}, expected {commit[:12]}"
            except (RepoError, subprocess.TimeoutExpired) as e:
                err = redact_text(redact(str(e)))
        return PushResult(redact(url), ref, commit, False, err or "not pushed", who)
