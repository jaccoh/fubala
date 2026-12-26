"""Land order: green stories of one project re-land one at a time, oldest
first, on row state (projects.land_lock_*), and a behind-base refusal never
sends a green story to the human gate while budget remains.

The fake Gitea is static and runs no land job: these tests prove the
runner's logic only, with the land sweeps driven by hand.
"""

import contextlib
import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from headless_helpers import use_script_fake
from sqlmodel import Session

from app import runner as runner_module
from app.main import create_app
from app.models import Project, Story
from tests.test_delivery_push import (
    ScriptedGW,
    _fake_gitea,
    _fast_land_polls,
    _green_statuses,
    _merge_calls,
    _push_project,
    _race_notes,
    _race_statuses,
    _start_race_story,
    _update_calls,
    init_remote,
    init_repo,
    note_events,
    run_to_human_review,
)

PRS = (7, 8, 9)


def _hand_driven(client):
    """Hard-off the scheduler and join any sweep thread: the test drives the
    land sweeps itself, so no clock decides an outcome."""
    runner = client.app.state.story_runner
    client.portal.call(runner.stop)
    runner._gitea_pool.shutdown(wait=True)
    return runner


def _updates(server, index: int) -> int:
    return len(
        [u for u in _update_calls(server) if f"/pulls/{index}/update" in u["path"]]
    )


def _lock_holder(runner, pid: str) -> str | None:
    with Session(runner.engine) as db:
        return db.get(Project, pid).land_lock_story_id


def _status_events(detail: dict) -> list[dict]:
    return [
        json.loads(e.get("data") or "{}")
        for e in detail.get("events", [])
        if e.get("kind") == "status"
    ]


def _wait_notes(detail: dict) -> list[dict]:
    return [n for n in note_events(detail) if n.get("land_wait")]


def _order_fake():
    """Three open PRs, all behind main (the merge base is not main's head)."""
    return _fake_gitea(
        pulls={
            index: {"merged": False, "mergeable": True, "state": "open"}
            for index in PRS
        },
        pr_numbers=list(PRS),
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        pull_heads={index: f"h{index}" for index in PRS},
    )


@contextlib.contextmanager
def _three_landing(tmp_path, monkeypatch, server, db_name):
    """Three stories of one project approved into `landing` (PRs 7, 8, 9,
    oldest first); yields (client, project id, story ids, gateway)."""
    monkeypatch.setattr(runner_module, "LAND_POLL_MIN_INTERVAL", 0.0)
    repo = init_repo(tmp_path)
    init_remote(tmp_path, repo)
    token_file = tmp_path / "token.txt"
    token_file.write_text("sekrit\n")
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / db_name))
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
        sids = []
        for index in PRS:
            story = client.post(
                "/api/v1/stories",
                json={
                    "title": f"feature {index}",
                    "execution": "headless",
                    "project_id": pid,
                },
            ).json()
            run_to_human_review(client, story["id"])
            approved = client.post(
                f"/api/v1/stories/{story['id']}/approve", json={"by": "t"}
            ).json()
            assert approved["status"] == "landing", approved
            assert approved["pr_index"] == index
            sids.append(story["id"])
        yield client, pid, sids, gw


def _first_merges_the_others_race(client, server, pid, sids):
    """PR 7 merges; PRs 8 and 9 then carry the race signature. One sweep:
    the oldest racer takes the turn and updates, the younger one waits."""
    runner = _hand_driven(client)
    server.pulls[7]["merged"] = True
    server.statuses["h8"] = _race_statuses()
    server.statuses["h9"] = _race_statuses()
    runner._poll_landing_sync()
    assert client.get(f"/api/v1/stories/{sids[0]}").json()["status"] == "done"
    assert (_updates(server, 8), _updates(server, 9)) == (1, 0), server.requests
    assert _lock_holder(runner, pid) == sids[1]
    return runner


def _assert_all_landed_untouched(client, server, sids):
    for sid in sids:
        detail = client.get(f"/api/v1/stories/{sid}").json()
        assert detail["status"] == "done", detail
        assert detail["error"] is None
        # no human action: the story never went back to the gate
        assert not [
            e
            for e in _status_events(detail)
            if e.get("landing") and e.get("to") == "human_review"
        ]
    # at most one extra CI run (one branch update) per PR
    assert [_updates(server, index) for index in PRS] == [0, 1, 1], server.requests


@pytest.mark.usefixtures("stub_proof")
def test_three_green_stories_land_one_at_a_time_oldest_first(tmp_path, monkeypatch):
    """(a) The younger PR is never updated while the older one is between
    its update and its merge; both land with no API action."""
    server = _order_fake()
    try:
        with _three_landing(tmp_path, monkeypatch, server, "order.db") as (
            client,
            pid,
            sids,
            _gw,
        ):
            runner = _first_merges_the_others_race(client, server, pid, sids)

            # the older story is between update and merge: the younger waits,
            # still landing, with ONE wait note however many sweeps pass
            runner._poll_landing_sync()
            runner._poll_landing_sync()
            waiting = client.get(f"/api/v1/stories/{sids[2]}").json()
            assert waiting["status"] == "landing", waiting
            assert waiting["error"] is None
            assert _wait_notes(waiting) == [{"land_wait": True, "holder": sids[1]}]
            assert _updates(server, 9) == 0, server.requests
            assert _lock_holder(runner, pid) == sids[1]

            # the older PR merges: its story is done and, in the same sweep,
            # the younger takes the turn and updates
            server.pulls[8]["merged"] = True
            runner._poll_landing_sync()
            assert client.get(f"/api/v1/stories/{sids[1]}").json()["status"] == "done"
            assert _updates(server, 9) == 1, server.requests
            assert _lock_holder(runner, pid) == sids[2]

            server.pulls[9]["merged"] = True
            runner._poll_landing_sync()
            _assert_all_landed_untouched(client, server, sids)
            # the holder left `landing`: the lock is free again
            assert _lock_holder(runner, pid) is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_restart_in_the_middle_of_an_ordered_landing_resumes_it(tmp_path, monkeypatch):
    """(b) The lock is row state: after a restart the holder is still the
    holder, the younger story still waits, and both land."""
    server = _order_fake()
    try:
        with _three_landing(tmp_path, monkeypatch, server, "restart.db") as (
            client,
            pid,
            sids,
            gw,
        ):
            _first_merges_the_others_race(client, server, pid, sids)

        # the app is closed; reopen it on the same database
        with TestClient(create_app(gateway=gw)) as client:
            runner = _hand_driven(client)
            assert _lock_holder(runner, pid) == sids[1]
            runner._poll_landing_sync()
            assert _lock_holder(runner, pid) == sids[1]
            assert _updates(server, 9) == 0, server.requests
            assert (
                client.get(f"/api/v1/stories/{sids[2]}").json()["status"] == "landing"
            )

            server.pulls[8]["merged"] = True
            runner._poll_landing_sync()
            assert _lock_holder(runner, pid) == sids[2]
            server.pulls[9]["merged"] = True
            runner._poll_landing_sync()
            _assert_all_landed_untouched(client, server, sids)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_behind_base_merge_refusal_after_an_update_stays_landing_and_re_lands(
    tmp_path, monkeypatch
):
    """(c) The incident's answer, 405 "head branch is behind the base
    branch", on the merge of our own updated head: no gate, one more branch
    update in the same poll, and the next green head merges."""
    _fast_land_polls(monkeypatch, dwell=3600)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["docs/x.md"]},
        merge_refusals=1,
        merge_refusal_answer=(405, "The head branch is behind the base branch"),
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "behind.db") as (
            client,
            sid,
            _approved,
        ):
            runner = _hand_driven(client)
            server.statuses["aaa"] = _green_statuses()
            runner._poll_landing_sync()  # starts the dwell clock
            monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
            runner._poll_landing_sync()  # dwell elapsed: one update
            assert len(_update_calls(server)) == 1, server.requests

            server.statuses["aaa-updated"] = _green_statuses()
            runner._poll_landing_sync()  # merge refused 405: update again
            assert len(_merge_calls(server)) == 1, server.requests
            assert len(_update_calls(server)) == 2, server.requests
            current = client.get(f"/api/v1/stories/{sid}").json()
            assert current["status"] == "landing", current
            assert current["error"] is None
            refused = [n for n in note_events(current) if n.get("merge_refused")]
            assert len(refused) == 1, note_events(current)
            assert refused[0]["http_status"] == 405
            assert "behind the base branch" in refused[0]["body"]

            server.statuses["aaa-updated-updated"] = _green_statuses()
            runner._poll_landing_sync()  # green on the new head: merged
            done = client.get(f"/api/v1/stories/{sid}").json()
            assert done["status"] == "done", done
            assert done["error"] is None
            merges = _merge_calls(server)
            assert len(merges) == 2, server.requests
            assert merges[1]["body"]["head_commit_id"] == "aaa-updated-updated"
            assert not [
                e for e in _status_events(done) if e.get("to") == "human_review"
                and e.get("landing")
            ]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_moved_base_spends_no_attempt_and_exhaustion_counts_other_merges(
    tmp_path, monkeypatch
):
    """(d) A lost race against a base head the story has not seen yet is
    free; only races against an unchanged base spend the budget. The real
    exhaustion says how many other merges happened, in error and event."""
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "budget.db") as (
            client,
            sid,
            _approved,
        ):
            runner = _hand_driven(client)
            # every head loses the race again
            for n in range(6):
                server.statuses["aaa" + "-updated" * n] = _race_statuses()

            def attempts():
                notes = _race_notes(client.get(f"/api/v1/stories/{sid}").json())
                return [(n["attempt"], bool(n.get("other_merge"))) for n in notes]

            runner._poll_landing_sync()  # the base head is new: free
            assert attempts() == [(0, True)]
            runner._poll_landing_sync()  # same base: the first real attempt
            assert attempts() == [(0, True), (1, False)]

            server.branches["main"] = "basehead3"  # another story merged
            runner._poll_landing_sync()
            assert attempts()[-1] == (1, True)  # the count did not move

            runner._poll_landing_sync()
            runner._poll_landing_sync()
            assert attempts() == [
                (0, True),
                (1, False),
                (1, True),
                (2, False),
                (3, False),
            ]
            assert len(_update_calls(server)) == 5, server.requests
            assert (
                client.get(f"/api/v1/stories/{sid}").json()["status"] == "landing"
            )

            runner._poll_landing_sync()  # budget spent on an unchanged base
            gate = client.get(f"/api/v1/stories/{sid}").json()
            assert gate["status"] == "human_review", gate
            assert gate["error"] == (
                "land failed: main moved during land (3 re-land attempts used)"
                "; 2 other merges during its attempts"
            )
            bounce = _status_events(gate)[-1]
            assert bounce["to"] == "human_review"
            assert bounce["other_merges"] == 2
            assert len(_update_calls(server)) == 5, server.requests
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_behind_base_merge_refusal_on_an_up_to_date_head_updates_once_more(
    tmp_path, monkeypatch
):
    """The other refusal site: the update says "up to date", the merge says
    "behind" (main moved in between). No gate; one more update, accepted."""
    _fast_land_polls(monkeypatch, dwell=3600)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["docs/x.md"]},
        update_up_to_date=1,
        merge_refusals=1,
        merge_refusal_answer=(405, "The head branch is behind the base branch"),
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "behind-utd.db") as (
            client,
            sid,
            _approved,
        ):
            runner = _hand_driven(client)
            server.statuses["aaa"] = _green_statuses()
            runner._poll_landing_sync()  # starts the dwell clock
            monkeypatch.setattr(runner_module, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
            runner._poll_landing_sync()  # up to date, merge refused, update
            assert len(_update_calls(server)) == 2, server.requests
            assert len(_merge_calls(server)) == 1, server.requests
            assert server.pull_heads[7] == "aaa-updated"
            current = client.get(f"/api/v1/stories/{sid}").json()
            assert current["status"] == "landing", current
            assert current["error"] is None
            refused = [n for n in note_events(current) if n.get("merge_refused")]
            assert [n["http_status"] for n in refused] == [405]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_waiting_story_makes_no_merge_post_until_it_holds_the_turn(
    tmp_path, monkeypatch
):
    """Green on our own updated head while another story holds the land
    lock: no merge POST, one wait note per holder; then the merge."""
    server = _order_fake()
    try:
        with _three_landing(tmp_path, monkeypatch, server, "wait-merge.db") as (
            client,
            pid,
            sids,
            _gw,
        ):
            runner = _hand_driven(client)
            now = datetime.now(UTC)
            with Session(runner.engine) as db:
                project = db.get(Project, pid)
                project.land_lock_story_id = sids[0]
                project.land_lock_at = now
                db.add(project)
                waiter = db.get(Story, sids[1])
                # our branch update replaced head "h8-old"; h8 is the new head
                waiter.land_state = runner_module._land_race_stamp(1, "h8-old", now)
                db.add(waiter)
                db.commit()
            server.statuses["h8"] = _green_statuses()

            def merges():
                return [m for m in _merge_calls(server) if "/pulls/8/merge" in m["path"]]

            runner._poll_landing_sync()
            runner._poll_landing_sync()
            assert merges() == [], server.requests
            waiting = client.get(f"/api/v1/stories/{sids[1]}").json()
            assert waiting["status"] == "landing", waiting
            assert _wait_notes(waiting) == [{"land_wait": True, "holder": sids[0]}]
            assert _lock_holder(runner, pid) == sids[0]

            # the holder leaves: the waiter takes the turn and merges
            server.pulls[7]["merged"] = True
            runner._poll_landing_sync()
            assert client.get(f"/api/v1/stories/{sids[0]}").json()["status"] == "done"
            done = client.get(f"/api/v1/stories/{sids[1]}").json()
            assert done["status"] == "done", done
            assert len(merges()) == 1, server.requests
            assert merges()[0]["body"]["head_commit_id"] == "h8"
            assert _wait_notes(done) == [{"land_wait": True, "holder": sids[0]}]
    finally:
        server.shutdown()
        server.server_close()


def _behind_race_fake():
    """One open PR, behind main, for the single-story race cases."""
    return _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        branches={"main": "basehead2"},
        merge_base="basehead1",
        compare_ahead=1,
        pull_heads={7: "aaa"},
    )


@pytest.mark.usefixtures("stub_proof")
def test_null_other_merges_count_reads_as_zero_at_exhaustion(tmp_path, monkeypatch):
    """A story that was mid-landing when the count column arrived has NULL:
    the exhaustion error and event say 0, not None."""
    server = _behind_race_fake()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "null-count.db") as (
            client,
            sid,
            _approved,
        ):
            runner = _hand_driven(client)
            with Session(runner.engine) as db:
                story = db.get(Story, sid)
                story.land_state = runner_module._land_race_stamp(
                    runner_module.LAND_RACE_MAX_ATTEMPTS, "old", datetime.now(UTC)
                )
                story.land_base_sha = "basehead2"
                story.land_other_merges = None
                db.add(story)
                db.commit()
            server.statuses["aaa"] = _race_statuses()
            runner._poll_landing_sync()
            gate = client.get(f"/api/v1/stories/{sid}").json()
            assert gate["status"] == "human_review", gate
            assert gate["error"].endswith("; 0 other merges during its attempts")
            bounce = _status_events(gate)[-1]
            assert bounce["to"] == "human_review"
            assert bounce["other_merges"] == 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_retry_land_starts_the_budget_evidence_from_zero(tmp_path, monkeypatch):
    """A fresh landing drops the previous landing's base head and count at
    its first green-unmerged poll."""
    _fast_land_polls(monkeypatch, dwell=3600)
    server = _fake_gitea(
        pulls={7: {"merged": False, "mergeable": True, "state": "open"}},
        pull_heads={7: "aaa"},
        pull_files={7: ["docs/x.md"]},
    )
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "fresh.db") as (
            client,
            sid,
            _approved,
        ):
            runner = _hand_driven(client)
            with Session(runner.engine) as db:
                story = db.get(Story, sid)
                story.land_base_sha = "basehead1"
                story.land_other_merges = 2
                db.add(story)
                db.commit()
            retried = client.post(
                f"/api/v1/stories/{sid}/retry-land", json={"by": "t"}
            ).json()
            assert retried["status"] == "landing", retried
            with Session(runner.engine) as db:
                assert db.get(Story, sid).land_other_merges == 2

            server.statuses[server.pull_heads[7]] = _green_statuses()
            runner._poll_landing_sync()  # first green-unmerged observation
            with Session(runner.engine) as db:
                story = db.get(Story, sid)
                assert story.status == "landing"
                assert story.land_state.startswith("land_green")
                assert story.land_base_sha is None
                assert story.land_other_merges == 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.usefixtures("stub_proof")
def test_race_path_looks_up_behind_once_per_poll(tmp_path, monkeypatch):
    server = _behind_race_fake()
    try:
        with _start_race_story(tmp_path, monkeypatch, server, "once.db") as (
            client,
            sid,
            _approved,
        ):
            runner = _hand_driven(client)
            calls = []
            real = runner_module._land_behind

            def counting(*args, **kwargs):
                calls.append(args)
                return real(*args, **kwargs)

            monkeypatch.setattr(runner_module, "_land_behind", counting)
            server.statuses["aaa"] = _race_statuses()
            runner._poll_landing_sync()
            assert len(calls) == 1, calls
            # the poll did take the race path: one re-land note, one update
            detail = client.get(f"/api/v1/stories/{sid}").json()
            assert len(_race_notes(detail)) == 1, detail
            assert len(_update_calls(server)) == 1, server.requests
    finally:
        server.shutdown()
        server.server_close()
