"""A release is reported only after its push is verified (level L1: mock world, scripted model, fake GitHub)."""

from __future__ import annotations

import shutil
import subprocess
import time

import pytest

from mocks.fake_github import CLIENT_ID, INSTALLATION, ORG, fake_github
from mocks.scripted_model import Script
from mocks.serve import serve
from mocks.simhours_driver import Driver
from vdh.frontdoor.server import build_app
from vdh.release.github_app import GitHubApp

from tests.integration.test_generic_unknown_client import SECRET, case, credits, make, submit, wait


def called(world, tool):
    return [c for c in world.factory_calls if c["tool"] == tool]


def order(drv, wurl):
    return submit(drv, wurl, "ord-1", "new_product", "2026-12-18T08:00:00Z", "Service credits app.")["product_id"]


def until(done, timeout=10):
    """The issue mirror runs after the order is live, so tests wait for it."""
    end = time.monotonic() + timeout
    while not done() and time.monotonic() < end:
        time.sleep(0.05)
    return done()


def use_github(fd, gh):
    fd.pipeline.settings.simhours_git_remote = None
    fd.pipeline.github = GitHubApp(client_id=CLIENT_ID, installation_id=INSTALLATION, private_key=gh.pem, org=ORG,
                                   api_url=gh.url, git_url=gh.url, sleep=lambda s: None)


def test_failed_push_blocks_a_new_product(tmp_path):
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    shutil.rmtree(bare)
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv = Driver(furl + "/mcp", SECRET)
        pid = order(drv, wurl + "/mcp")
        st = wait(drv, "ord-1", "live")
    assert st["state"] == "failed" and "not verified on the remote" in st["note"]
    assert ledger.read("gate_decisions").records[0].passed  # the checks passed; only the push stopped it
    assert not called(world, "mark_build_complete") and ledger.read("releases").records == []
    assert fd.runtime.resolve(pid) is None
    issues = (settings.home / "products" / pid / "repo" / "issues").glob("*.md")
    assert any("push not verified" in p.read_text() for p in issues)


def test_failed_push_blocks_a_change_and_the_old_version_keeps_serving(tmp_path):
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv = Driver(furl + "/mcp", SECRET)
        pid = order(drv, wurl + "/mcp")
        assert wait(drv, "ord-1", "live")["state"] == "live"
        shutil.rmtree(bare)
        world.knowledge["dana"].insert(0, (("rate", "credit"), "From now on each full hour of outage earns 3% of "
                                                                "the monthly charge."))
        submit(drv, wurl + "/mcp", "chg-1", "change", "2026-12-18T12:00:00Z", "Our rate goes up.", product_id=pid)
        st = wait(drv, "chg-1", "live")
        assert st["state"] == "failed" and "not verified on the remote" in st["note"]
        assert not called(world, "report_change_live")
        assert [r.version for r in ledger.read("releases").records] == ["1"]
        r = case(drv, pid, "d1", "C1", "A1")
        assert r["served_by_version"] == "1" and credits(world, "A1") == [960]


def test_github_app_release_end_to_end(tmp_path):
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    with fake_github(tmp_path / "github") as gh, serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        use_github(fd, gh)
        drv = Driver(furl + "/mcp", SECRET)
        pid = order(drv, wurl + "/mcp")
        st = wait(drv, "ord-1", "live")
        assert st["state"] == "live", st
        rel = called(world, "mark_build_complete")[0]["release"]
        assert rel["repo_url"] == f"{gh.url}/{ORG}/{pid}.git" and [c["name"] for c in gh.created] == [pid]
        head = subprocess.run(["git", "-C", str(gh.bare(pid)), "rev-parse", "main"], capture_output=True, text=True)
        assert head.stdout.strip() == rel["commit_sha"] and ledger.read("releases").records[0].pushed_verified
        tokens = list(gh.tokens)
    written = b"".join(p.read_bytes() for p in settings.home.rglob("*") if p.is_file())
    assert tokens and not any(t.encode() in written for t in tokens)


@pytest.mark.parametrize("flag", ["deny_create", "reject_push"])
def test_github_refusal_blocks_the_release(tmp_path, flag):
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    with fake_github(tmp_path / "github") as gh, serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        use_github(fd, gh)
        setattr(gh, flag, True)
        drv = Driver(furl + "/mcp", SECRET)
        order(drv, wurl + "/mcp")
        st = wait(drv, "ord-1", "live")
        assert st["state"] == "failed" and "not verified on the remote" in st["note"]
        assert not called(world, "mark_build_complete") and ledger.read("releases").records == []


def test_simhours_remote_takes_priority_over_the_app(tmp_path):
    from vdh.config import Settings
    from vdh.pipeline.generic import create_generic_front_door
    fd = create_generic_front_door(Settings(_env_file=None, vdh_home=tmp_path, vdh_registration_secret=SECRET,
                                            simhours_git_remote="/some/remote", vdh_github_app_enabled=True))
    assert fd.pipeline.github is None


def rate_goes_up(world):
    world.knowledge["dana"].insert(0, (("rate", "credit"), "From now on each full hour of outage earns 3% of "
                                                            "the monthly charge."))


@pytest.mark.parametrize("flag", ["reject_push", "wrong_sha"])
def test_app_mode_blocked_change_then_the_next_change_goes_live(tmp_path, flag):
    """One repository for the product's whole life. A blocked v2 leaves v1 serving and does not block v3."""
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    settings.vdh_github_issues_mirror = True
    with fake_github(tmp_path / "github") as gh, serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        use_github(fd, gh)
        drv, url = Driver(furl + "/mcp", SECRET), wurl + "/mcp"
        pid = order(drv, url)
        assert wait(drv, "ord-1", "live")["state"] == "live"
        rate_goes_up(world)
        setattr(gh, flag, True)
        submit(drv, url, "chg-1", "change", "2026-12-18T12:00:00Z", "Our rate goes up.", product_id=pid)
        assert wait(drv, "chg-1", "live")["state"] == "failed"
        assert fd.runtime.resolve(pid).version == "1" and not called(world, "report_change_live")
        assert case(drv, pid, "d1", "C1", "A1")["served_by_version"] == "1"
        setattr(gh, flag, False)
        if flag == "wrong_sha":  # put main back to a commit the product's history contains
            v1 = ledger.read("releases").records[0].commit
            subprocess.run(["git", "-C", str(gh.bare(pid)), "update-ref", "refs/heads/main", v1], check=True)
        submit(drv, url, "chg-2", "change", "2026-12-18T13:00:00Z", "Our rate goes up.", product_id=pid)
        st = wait(drv, "chg-2", "live")
        assert st["state"] == "live", st
        files = list((settings.home / "products" / pid / "repo" / "issues").glob("ISSUE-*.md"))
        assert len(files) >= 4 and until(lambda: len(gh.issues) == len(files))
        assert fd.runtime.resolve(pid).version == "3" and len(gh.created) == 1
        rels = ledger.read("releases").records
        assert [(r.version, r.order_id) for r in rels] == [("1", "ord-1"), ("3", "chg-2")]
        for r in rels:
            assert r.client_name == "Brookside Water" and r.sim_run_id == "run-u-1" and str(r.mold_version) == r.version
            assert r.pushed_as.startswith("GitHub App ") and r.commit_author.startswith("vdh-harness ")
            g = ["git", "-C", str(gh.bare(pid))]
            subprocess.run([*g, "merge-base", "--is-ancestor", r.commit, "main"], check=True)
            msg = subprocess.run([*g, "log", "-1", "--format=%(trailers)", r.commit], capture_output=True, text=True).stdout
            for line in (f"Order: {r.order_id}", "Client: Brookside Water", "Run: run-u-1",
                         f"Mold-Version: {r.version}", f"Mold-SHA256: {r.mold_sha256}"):
                assert line in msg


def test_issue_mirror_failure_does_not_affect_the_release(tmp_path):
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    settings.vdh_github_issues_mirror = True
    with fake_github(tmp_path / "github") as gh, serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        use_github(fd, gh)
        drv = Driver(furl + "/mcp", SECRET)
        gh.lose_issue_answer = True
        pid = order(drv, wurl + "/mcp")
        assert wait(drv, "ord-1", "live")["state"] == "live"
        assert until(lambda: len(gh.issues) == 1 and not fd.orders._tasks)
        assert fd.runtime.resolve(pid).version == "1"
        assert (settings.home / "products" / pid / "repo" / "issues" / "ISSUE-0001.md").exists()


def test_unexpected_error_during_a_change_hands_held_cases_to_a_person(tmp_path, monkeypatch):
    world, settings, fd, hold, bare, ledger = make(tmp_path, Script())
    with serve(world.build()) as wurl, serve(build_app(fd)) as furl:
        drv, url = Driver(furl + "/mcp", SECRET), wurl + "/mcp"
        pid = order(drv, url)
        assert wait(drv, "ord-1", "live")["state"] == "live"
        hold.armed = True
        submit(drv, url, "chg-1", "change", "2026-12-18T12:00:00Z", "Our rate goes up.", product_id=pid)
        assert hold.reached.wait(20)
        held = case(drv, pid, "d7", "C7", "A7", vt="2026-12-18T12:05:00Z", opened="2026-12-18T12:05:00Z")
        assert held["status"] == "deferred"

        async def boom(*a, **k):
            raise RuntimeError("unexpected")
        monkeypatch.setattr(fd.pipeline, "_build_and_gate", boom)
        hold.opened.set()
        assert wait(drv, "chg-1", "live")["state"] == "failed"
        assert "C7" in world.escalations
