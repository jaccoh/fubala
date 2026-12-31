"""PR lane: a CI test-pod timeout reruns the land once before the story parks."""

import json
from pathlib import Path

from fastapi.testclient import TestClient
from headless_helpers import (
    use_script_fake,
    wait_for_status,
)

from app import pr as pr_module
from app import runner as runner_module
from app.main import create_app
from tests.test_delivery_push import (
    ScriptedGW,
    _fake_gitea,
    _push_project,
    init_remote,
    init_repo,
    note_events,
    run_to_human_review,
)

CI_LOGS = Path(__file__).parent / "fixtures" / "ci_logs"
TIMEOUT_LOG = (CI_LOGS / "run_timeout_output.log").read_text()
RED_LOG = (CI_LOGS / "run_4327.log").read_text()
REFUSED_LOG = (CI_LOGS / "run_merge_refused.log").read_text()


def _land_with_log(tmp_path, monkeypatch, log_text):
    """Drive a story into `landing` whose CI status fails with `log_text` as
    the failed job log; returns (client ctx pieces) via a generator-free helper."""
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    server = _fake_gitea(pulls={7: {"merged": False, "mergeable": True, "state": "open"}})
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "ci_timeout.db"))
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)
    monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 1.0)
    monkeypatch.setattr(
        pr_module, "failed_job_logs_with_run", lambda *a, **k: (log_text, 41)
    )
    return repo, token_file, server


def _drive(tmp_path, monkeypatch, log_text, check):
    repo, token_file, server = _land_with_log(tmp_path, monkeypatch, log_text)
    try:
        gw = ScriptedGW()
        use_script_fake(tmp_path, monkeypatch, gw)
        with TestClient(create_app(gateway=gw)) as client:
            client.patch(
                "/api/v1/settings",
                json={
                    "story_poll_interval": 0.05,
                    "project_root": repo,
                    "write_tools_enabled": True,
                    "default_model": "echo/dev",
                },
            )
            pid = _push_project(client, repo, server, token_file)
            sid = client.post(
                "/api/v1/stories",
                json={"title": "feature", "execution": "headless", "project_id": pid},
            ).json()["id"]
            run_to_human_review(client, sid)
            approved = client.post(
                f"/api/v1/stories/{sid}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing"
            server.statuses[approved["pushed_sha"]] = {
                "status": "failure",
                "statuses": [{"status": "failure", "description": "Failing after 35m"}],
            }
            check(client, sid, server)
    finally:
        server.shutdown()
        server.server_close()


def test_first_timeout_reruns_and_second_parks(tmp_path, monkeypatch):
    def check(client, sid, server):
        deadline_notes = []
        import time

        end = time.time() + 30
        while time.time() < end:
            detail = client.get(f"/api/v1/stories/{sid}").json()
            deadline_notes = [n for n in note_events(detail) if n.get("infra_retry")]
            if deadline_notes:
                break
            time.sleep(0.05)
        assert deadline_notes, "no infra retry note"
        assert detail["status"] == "landing"
        assert detail["error"] is None
        assert deadline_notes[0]["attempt"] == 1
        assert deadline_notes[0]["run_id"] == 41
        assert server.reruns == [41]

        gate = wait_for_status(client, sid, ("human_review",))
        assert "CI pod timeout" in gate["error"]
        assert server.reruns == [41]
        notes = [n for n in note_events(client.get(f"/api/v1/stories/{sid}").json())
                 if n.get("infra_retry")]
        assert len(notes) == 1, json.dumps(notes)

    _drive(tmp_path, monkeypatch, TIMEOUT_LOG, check)


def test_non_timeout_failure_bounces_as_before(tmp_path, monkeypatch):
    def check(client, sid, server):
        gate = wait_for_status(client, sid, ("human_review",))
        assert gate["error"] == "land failed: Failing after 35m"
        assert server.reruns == []

    _drive(tmp_path, monkeypatch, RED_LOG, check)


def test_refused_merge_shows_the_forge_text_and_spends_no_retry(tmp_path, monkeypatch):
    def check(client, sid, server):
        gate = wait_for_status(client, sid, ("human_review",))
        assert gate["error"] == (
            "land failed: merge refused: Not all required status checks successful"
        )
        assert server.reruns == []
        notes = note_events(client.get(f"/api/v1/stories/{sid}").json())
        assert [n for n in notes if n.get("infra_retry")] == []

    _drive(tmp_path, monkeypatch, REFUSED_LOG, check)


def test_merge_refusal_is_the_last_refused_answer_with_a_message():
    refusal = runner_module._merge_refusal
    assert refusal('merge API returned 500\nmerge failed:\n{"message":"boom"}') == "boom"
    assert refusal('merge API returned 200\n{"message":"fine"}') is None
    assert refusal("merge API returned 405\nnot json") is None
