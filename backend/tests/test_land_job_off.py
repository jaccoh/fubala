"""land_job=false (Gitea): a green, mergeable, up-to-date PR merges on the
first poll, with no dwell and no branch update. land_job=true stays as is."""

import time

import pytest
from headless_helpers import use_script_fake  # noqa: F401

from tests.test_delivery_push import (
    _fake_gitea,
    _green_statuses,
    _merge_calls,  # noqa: F401
    _start_race_story,
    _update_calls,
    note_events,
    wait_status,
)


def _server(**kw):
    pulls = kw.pop("pulls", {7: {"merged": False, "mergeable": True, "state": "open"}})
    return _fake_gitea(
        pulls=pulls,
        pull_heads={7: "aaa"},
        pull_files=kw.pop("pull_files", {7: ["backend/app/runner.py"]}),
        **kw,
    )


def _land_job_off(client, approved):
    res = client.patch(
        f"/api/v1/projects/{approved['project_id']}", json={"land_job": False}
    )
    assert res.status_code == 200, res.text


def _notes(client, sid, key):
    detail = client.get(f"/api/v1/stories/{sid}").json()
    return [n for n in note_events(detail) if n.get(key)]


def _fast(monkeypatch, dwell=3600):
    from tests.test_delivery_push import _fast_land_polls

    _fast_land_polls(monkeypatch, dwell=dwell)


def _status_reads(server, sha="aaa"):
    return sum(
        1
        for r in list(server.requests)
        if r["method"] == "GET"
        and r["path"].split("?", 1)[0].endswith(f"/commits/{sha}/status")
    )


def _wait_status_reads(server, at_least, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline and _status_reads(server) < at_least:
        time.sleep(0.05)
    assert _status_reads(server) >= at_least, server.requests


@pytest.mark.usefixtures("stub_proof")
def test_green_mergeable_pr_merges_on_the_first_poll(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "a.db") as (client, sid, ap):
            _land_job_off(client, ap)
            server.statuses["aaa"] = _green_statuses()
            done = wait_status(client, sid, ("done",), timeout=90.0)
            assert done["error"] is None
            assert _update_calls(server) == []
            merges = _merge_calls(server)
            assert len(merges) == 1
            assert merges[0]["body"]["head_commit_id"] == "aaa"
            assert [n for n in _notes(client, sid, "merged") if n.get("land_job") is False]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_the_skipped_entries_payload_merges(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "b.db") as (client, sid, ap):
            _land_job_off(client, ap)
            names = ["lint", "type-check", "security-check", "frontend-check", "unit-tests"]
            skipped = [
                "build-a", "build-b", "build-c", "deploy-staging", "e2e-tests",
                "teardown-staging", "release-tag", "deploy-prod", "build-d", "build-e",
            ]
            server.statuses["aaa"] = {
                "status": "success",
                "statuses": [{"status": "success", "context": n} for n in names]
                + [{"status": "skipped", "context": n} for n in skipped],
            }
            wait_status(client, sid, ("done",), timeout=90.0)
            assert len(_merge_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_mergeable_none_waits_with_one_note_then_merges(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server(pulls={7: {"merged": False, "mergeable": None, "state": "open"}})
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "c.db") as (client, sid, ap):
            _land_job_off(client, ap)
            server.statuses["aaa"] = _green_statuses()
            deadline = time.time() + 30.0
            while time.time() < deadline and not _notes(client, sid, "land_waiting_mergeable"):
                time.sleep(0.05)
            before = _status_reads(server)
            _wait_status_reads(server, before + 2)  # more None polls on the same sha
            assert len(_notes(client, sid, "land_waiting_mergeable")) == 1
            assert _merge_calls(server) == []
            assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"
            server.pulls[7] = {"merged": False, "mergeable": True, "state": "open"}
            wait_status(client, sid, ("done",), timeout=90.0)
            assert len(_merge_calls(server)) == 1
            assert len(_notes(client, sid, "land_waiting_mergeable")) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_ci_path_pr_never_merges_this_way(tmp_path, monkeypatch):
    _fast(monkeypatch, dwell=0.3)
    server = _server(pull_files={7: [".gitea/workflows/ci.yml"]})
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "d.db") as (client, sid, ap):
            _land_job_off(client, ap)
            server.statuses["aaa"] = _green_statuses()
            deadline = time.time() + 30.0
            while time.time() < deadline and not _notes(client, sid, "ci_pr_green"):
                time.sleep(0.05)
            assert _notes(client, sid, "ci_pr_green")
            assert _merge_calls(server) == []
            assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_behind_pr_updates_the_branch_then_merges_on_the_next_poll(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server(branches={"main": "basehead2"}, merge_base="basehead1", compare_ahead=1)
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "e.db") as (client, sid, ap):
            _land_job_off(client, ap)
            server.statuses["aaa"] = _green_statuses()
            deadline = time.time() + 30.0
            while time.time() < deadline and not _update_calls(server):
                time.sleep(0.05)
            assert len(_update_calls(server)) == 1, server.requests
            assert _merge_calls(server) == []
            # the update moved the head and caught the branch up with its base
            server.merge_base = "basehead2"
            server.statuses["aaa-updated"] = _green_statuses()
            wait_status(client, sid, ("done",), timeout=90.0)
            merges = _merge_calls(server)
            assert len(merges) == 1
            assert merges[0]["body"]["head_commit_id"] == "aaa-updated"
            assert len(_update_calls(server)) == 1
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_pending_never_merges(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "f.db") as (client, sid, ap):
            server.statuses["aaa"] = {
                "status": "pending",
                "statuses": [{"status": "pending", "context": "ci"}],
            }
            _land_job_off(client, ap)
            before = _status_reads(server)
            _wait_status_reads(server, before + 2)
            assert _merge_calls(server) == [] and _update_calls(server) == []
            assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_default_land_job_keeps_the_dwell(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "g.db") as (client, sid, ap):
            server.statuses["aaa"] = _green_statuses()
            before = _status_reads(server)
            _wait_status_reads(server, before + 2)
            assert _merge_calls(server) == [] and _update_calls(server) == []
            assert client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_failure_goes_to_human_review(tmp_path, monkeypatch):
    _fast(monkeypatch)
    server = _server()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "h.db") as (client, sid, ap):
            server.statuses["aaa"] = {
                "status": "failure",
                "statuses": [{"status": "failure", "context": "ci"}],
            }
            _land_job_off(client, ap)
            detail = wait_status(client, sid, ("human_review",), timeout=90.0)
            assert "land failed" in (detail["error"] or "")
            assert _merge_calls(server) == []
    finally:
        server.shutdown()
        server.server_close()
