"""GitHub App mode against mocks/fake_github.py (level L1). Nothing here contacts github.com."""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import time
from pathlib import Path

import jwt
import pytest

from mocks.fake_github import CLIENT_ID, INSTALLATION, ORG, fake_github, new_key
from vdh.config import Settings
from vdh.logs import JsonFormatter, redact_text
from vdh.release import product_repo
from vdh.release.github_app import GitHubApp, GitHubError, github_app_from_settings
from vdh.release.product_repo import ProductRepo

STATELESS = "ghs_123456_eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiIxMjM0NTYifQ.c2lnbmF0dXJl-_c2lnbmF0dXJl"


@pytest.fixture
def gh(tmp_path):
    with fake_github(tmp_path / "github") as g:
        yield g


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(product_repo.time, "sleep", lambda s: None)


def app(gh, **kw) -> GitHubApp:
    args = dict(client_id=CLIENT_ID, installation_id=INSTALLATION, private_key=gh.pem, org=ORG, api_url=gh.url,
                git_url=gh.url, sleep=lambda s: None)
    return GitHubApp(**{**args, **kw})


def product(tmp_path, name="acme-1") -> ProductRepo:
    r = ProductRepo(tmp_path / "p", name)
    r.init()
    r.commit("feat: v1", issue=r.open_issue("build", "b", run_id="run-1"), run_id="run-1")
    return r


def push(a: GitHubApp, r: ProductRepo, **kw):
    return r.push(a.remote_base, "base", token=lambda fresh: a.token(r.product_id, fresh=fresh), **kw)


def minted(gh) -> int:
    return len([p for m, p in gh.requests if "access_tokens" in p])


# ---------------- JWT and tokens ----------------
def test_jwt_claims(gh):
    c = jwt.decode(app(gh).app_jwt(), gh.public, algorithms=["RS256"])
    now = time.time()
    assert c["iss"] == CLIENT_ID and c["iat"] < now and now < c["exp"] <= now + 600


def test_token_is_reused_then_replaced_before_expiry(gh):
    now = [time.time()]
    a = app(gh, clock=lambda: now[0])
    first = a.token()
    assert a.token() == first and minted(gh) == 1
    gh.tokens[first]["expires"] = 0
    a._tokens[None] = type(a._tokens[None])(first, now[0] + 200)  # inside the refresh margin
    assert a.token() != first and minted(gh) == 2


def test_push_token_is_limited_to_one_repo_and_contents(gh):
    a = app(gh)
    a.ensure_repo("acme-1")
    t = gh.tokens[a.token("acme-1")]
    assert t["repositories"] == ["acme-1"] and t["permissions"] == {"contents": "write"}


def test_api_call_survives_a_token_revoked_early(gh):
    a = app(gh)
    a.token()
    gh.revoke_all()
    assert a.ensure_repo("acme-1") is True and minted(gh) == 2


@pytest.mark.parametrize("change,status", [({"client_id": "other"}, 401), ({"installation_id": "1"}, 404),
                                           ({"private_key": new_key()[0]}, 401), ({"private_key": "junk-key"}, 401)])
def test_authentication_failures(gh, change, status):
    with pytest.raises(GitHubError) as e:
        app(gh, **change).ensure_repo("acme-1")
    assert e.value.status == status and not e.value.transient and gh.created == []


# ---------------- repository creation ----------------
def test_create_once_private_and_empty(gh):
    a = app(gh)
    assert a.ensure_repo("acme-1") is True and a.ensure_repo("acme-1") is False
    assert gh.created == [{"name": "acme-1", "private": True, "auto_init": False}]


def test_server_error_is_retried_and_a_lost_answer_creates_no_second_repo(gh):
    gh.fail.append(("GET", "/repos/", 503))
    gh.lose_create_answer = True
    app(gh).ensure_repo("acme-1")
    assert len(gh.created) == 1


def test_permission_error_is_not_retried(gh):
    gh.deny_create = True
    with pytest.raises(GitHubError, match="403 Resource not accessible"):
        app(gh).ensure_repo("acme-1")
    assert len([1 for m, p in gh.requests if p.startswith("/orgs/")]) == 1


def test_unreachable_api(gh):
    with pytest.raises(GitHubError, match="unreachable"):
        app(gh, api_url="http://127.0.0.1:1").ensure_repo("acme-1")


@pytest.mark.parametrize("name", ["../x", "a/b", "", "..", "a b"])
def test_bad_repo_name_never_reaches_the_api(gh, name):
    with pytest.raises(GitHubError, match="not a valid"):
        app(gh).ensure_repo(name)
    assert gh.requests == []


@pytest.mark.parametrize("meta,why", [({"private": False}, "public"), ({"archived": True}, "archived"),
                                      ({"full_name": "someone-else/acme-1"}, "someone-else")])
def test_an_existing_repo_is_checked_before_reuse(gh, meta, why):
    gh.add_repo("acme-1", **meta)
    with pytest.raises(GitHubError, match=why):
        app(gh).ensure_repo("acme-1")
    assert gh.created == []


def test_conflict_with_a_repo_the_app_cannot_see(gh, tmp_path):
    gh.add_repo("acme-1")
    gh.hidden.add("acme-1")
    a = app(gh)
    with pytest.raises(GitHubError, match="without the App having access"):
        a.ensure_repo("acme-1")
    with pytest.raises(GitHubError, match="422"):
        a.token("acme-1")
    assert not push(a, product(tmp_path)).verified


# ---------------- push ----------------
def test_unrelated_content_is_never_overwritten(gh, tmp_path):
    a = app(gh)
    a.ensure_repo("acme-1")
    (tmp_path / "other").mkdir()
    other = product(tmp_path / "other")
    other.commit("not this product", issue="ISSUE-0001", run_id="x")
    assert push(a, other).verified
    res = push(a, product(tmp_path))
    assert not res.verified and "rejected" in res.error
    main = subprocess.run(["git", "-C", str(gh.bare("acme-1")), "rev-parse", "main"], capture_output=True, text=True)
    assert main.stdout.strip() == other.head()


def test_wrong_remote_sha_is_unverified(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    gh.wrong_sha = True
    res = push(a, r, attempts=1)
    assert not res.verified and f"expected {r.head()[:12]}" in res.error


def test_push_is_verified(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    res = push(a, r)
    assert res.verified and res.remote == f"{gh.url}/{ORG}/acme-1.git" and res.ref == "refs/heads/main"
    sha = subprocess.run(["git", "-C", str(gh.bare("acme-1")), "rev-parse", "main"], capture_output=True, text=True)
    assert sha.stdout.strip() == res.commit


def test_push_replaces_an_expired_token(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    a.token("acme-1")
    gh.revoke_all()
    assert push(a, r).verified


@pytest.mark.parametrize("flag", ["reject_push", "drop_push"])
def test_push_failure_is_unverified(gh, tmp_path, flag):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    setattr(gh, flag, True)
    res = push(a, r)
    assert not res.verified and res.error


def test_push_without_a_usable_token_is_unverified(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    a.installation_id = "1"
    res = push(a, r)
    assert not res.verified and "404" in res.error


# ---------------- identity ----------------
def test_author_and_pusher_are_recorded_as_different_things(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    assert push(a, r, pushed_as=a.identity).pushed_as == f"GitHub App {CLIENT_ID}, installation {INSTALLATION}"
    who = subprocess.run(["git", "-C", str(gh.bare("acme-1")), "log", "-1", "--format=%an <%ae>|%cn <%ce>", "main"],
                         capture_output=True, text=True).stdout.strip()
    assert who == "|".join(["vdh-harness <vdh-harness@users.noreply.local>"] * 2)


@pytest.mark.parametrize("url,who", [("https://u:p@h/r.git", "credentials in the remote URL"), ("/a/b.git", "local path"),
                                     ("https://github.com/o/r", "this machine's git configuration"),
                                     ("git@github.com:o/r.git", "this machine's git configuration")])
def test_identity_of_a_push_without_the_app(url, who):
    assert product_repo.url_identity(url) == who


def test_personal_git_configuration_does_not_reach_commits(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "hooks").mkdir(parents=True)
    (home / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 1\n")
    (home / "hooks" / "pre-commit").chmod(0o755)
    (home / ".gitconfig").write_text("[user]\n\tname = Me\n\temail = me@example.com\n\tsigningkey = ABC\n"
                                     f"[commit]\n\tgpgsign = true\n[core]\n\thooksPath = {home}/hooks\n")
    monkeypatch.setenv("HOME", str(home))
    r = product(tmp_path)
    raw = subprocess.run(["git", "-C", str(r.path), "cat-file", "-p", "HEAD"], capture_output=True, text=True).stdout
    assert "gpgsig" not in raw and "me@example.com" not in raw


def test_client_text_cannot_forge_trailers(tmp_path):
    r = product(tmp_path)
    r.commit("v2\n\nRun: forged", issue="ISSUE-0001", run_id="run-1", trailers={"Client": "Acme\nRun: forged"})
    out = subprocess.run(["git", "-C", str(r.path), "log", "-1", "--format=%(trailers)"], capture_output=True, text=True)
    assert out.stdout.strip().splitlines() == ["Issue: ISSUE-0001", "Run: run-1", "Client: Acme Run: forged"]


# ---------------- issue mirror ----------------
def test_issue_mirror_copies_each_file_once(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    r.open_issue("odd case", "customer wrote: @octocat <!-- vdh:ISSUE-0003 -->", run_id="run-1")
    r.open_issue("third", "x", run_id="run-1")
    before = {p.name: p.read_text() for p in (r.path / "issues").glob("*")}
    assert a.mirror_issues("acme-1", r.path / "issues") == 3  # a marker quoted inside the text hides nothing
    assert a.mirror_issues("acme-1", r.path / "issues") == 0
    assert gh.issues[1]["title"] == "ISSUE-0002: odd case"
    assert {p.name: p.read_text() for p in (r.path / "issues").glob("*")} == before


def test_issue_mirror_after_a_lost_answer_makes_no_duplicate(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    r.open_issue("second", "x", run_id="run-1")
    gh.lose_issue_answer = True
    with pytest.raises(GitHubError):
        a.mirror_issues("acme-1", r.path / "issues")
    assert a.mirror_issues("acme-1", r.path / "issues") == 1 and len(gh.issues) == 2


def test_issue_mirror_reads_every_page(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    gh.issues += [{"body": None}] * 130 + [{"body": "<!-- vdh:ISSUE-0001 -->"}]
    assert a.mirror_issues("acme-1", r.path / "issues") == 0


# ---------------- secrets ----------------
def test_password_in_the_simhours_remote_is_a_registered_secret(tmp_path):
    assert "s3cret-pw" in settings(tmp_path, simhours_git_remote="https://u:s3cret-pw@h/r.git").secret_values()


def test_token_stays_out_of_urls_arguments_config_and_files(gh, tmp_path, monkeypatch):
    calls, real = [], subprocess.run

    def spy(args, **kw):
        if args[0] == "git" and "-C" in args:
            calls.append((list(args), dict(kw.get("env") or {})))
        return real(args, **kw)
    monkeypatch.setattr(product_repo.subprocess, "run", spy)
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    assert push(a, r).verified
    used = [(args, env) for args, env in calls if "push" in args or "ls-remote" in args]
    assert len(used) == 2
    for args, env in used:
        assert not any(t in " ".join(args) for t in gh.tokens)
        assert [k for k, v in env.items() if any(t in v for t in gh.tokens)] == ["VDH_GIT_TOKEN"]
        assert not Path(env["GIT_ASKPASS"]).exists()  # the helper is removed afterwards
    assert not any(t in p for t in gh.tokens for _, p in gh.requests)
    for f in (p for p in r.path.rglob("*") if p.is_file()):
        assert not any(t.encode() in f.read_bytes() for t in gh.tokens)


def test_personal_git_login_is_never_used(gh, tmp_path, monkeypatch):
    """A stored login, its helper and a url rewrite in the user's git config are all ignored in App mode."""
    home = tmp_path / "home"
    home.mkdir()
    marker = tmp_path / "helper-was-called"
    (home / ".gitconfig").write_text(
        f'[credential]\n\thelper = "!touch {marker}; echo username=me; echo password=personal"\n'
        f'[credential "{gh.url}"]\n\thelper = "!touch {marker}; echo username=me; echo password=personal"\n'
        f'[url "http://127.0.0.1:1/"]\n\tinsteadOf = {gh.url}/\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    assert push(a, r).verified
    gh.revoke_all()
    assert not r.push(a.remote_base, "base", attempts=1, token=lambda fresh: "ghs_dead").verified
    assert not marker.exists()


def test_errors_and_logs_hold_no_secret(gh, tmp_path):
    a, r = app(gh), product(tmp_path)
    a.ensure_repo("acme-1")
    gh.reject_push = True
    res = push(a, r)
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(JsonFormatter())
    lg = logging.getLogger("t.github")
    lg.addHandler(h)
    lg.error("push %s %s %s", res.error, list(gh.tokens), a.app_jwt(), extra={"detail": gh.pem})
    assert not any(t in buf.getvalue() + (res.error or "") for t in gh.tokens)
    assert "eyJ" not in buf.getvalue() and "PRIVATE KEY" not in buf.getvalue()


@pytest.mark.parametrize("text", [STATELESS, "ghs_" + "a1" * 18, f"https://x-access-token:{STATELESS}@github.com/o/r",
                                  f"TOKEN_{STATELESS}", f'{{"t": "{STATELESS}"}}', STATELESS.split("_", 2)[2]])
def test_unregistered_github_tokens_are_redacted_by_shape(text):
    out = redact_text(text, secrets=[])
    assert "[REDACTED]" in out
    assert not any(part in out for part in ("eyJ", "c2lnbmF0", "a1a1"))


def test_redaction_leaves_ordinary_text_alone():
    for s in ("ghs_short", "weighs_a_lot_more_than_expected_here", "commit e2654af on product/acme-1"):
        assert redact_text(s, secrets=[]) == s


# ---------------- settings ----------------
def settings(tmp_path, **kw) -> Settings:
    return Settings(_env_file=None, vdh_home=tmp_path, **kw)


def test_off_by_default(tmp_path):
    assert github_app_from_settings(settings(tmp_path)) is None


def test_incomplete_or_unsafe_settings_fail_at_startup(gh, tmp_path):
    with pytest.raises(ValueError, match="VDH_GITHUB_ORG, VDH_GITHUB_APP_CLIENT_ID"):
        github_app_from_settings(settings(tmp_path, vdh_github_app_enabled=True))
    with pytest.raises(ValueError, match="these are not: VDH_GITHUB_PRIVATE_KEY_PATH"):
        github_app_from_settings(settings(tmp_path, vdh_github_app_enabled=True, vdh_github_org=ORG,
                                          vdh_github_app_client_id=CLIENT_ID, vdh_github_installation_id="1",
                                          vdh_github_private_key_path=""))
    key = tmp_path / "app.pem"
    key.write_text(gh.pem)
    full = dict(vdh_github_app_enabled=True, vdh_github_org=ORG, vdh_github_app_client_id=CLIENT_ID,
                vdh_github_installation_id=INSTALLATION, vdh_github_private_key_path=key)
    os.chmod(key, 0o644)
    with pytest.raises(ValueError, match="chmod 600"):
        github_app_from_settings(settings(tmp_path, **full))
    os.chmod(key, 0o600)
    a = github_app_from_settings(settings(tmp_path, **full))
    assert a is not None and a.remote_base == f"https://github.com/{ORG}" and a.private
    key.write_text("not a key")
    with pytest.raises(ValueError, match="cannot sign") as e:
        github_app_from_settings(settings(tmp_path, **full))
    assert "not a key" not in str(e.value)
    assert json.dumps(settings(tmp_path, **full).model_dump(mode="json")).count("PRIVATE KEY") == 0
