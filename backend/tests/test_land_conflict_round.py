"""Automatic land-conflict rounds: take main in, resolve, verify, re-land.

Real git repos, a runner whose loop is NOT started; the coder round and the
re-land are stubbed (the coder prompt and the re-land call are what we
observe). The per-PR poller branch is forced with a stub PR info: a real
Gitea `mergeable: False` is not reproducible in this fixture.
"""

import asyncio
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, select

from app import finish, forge_errors, train, workspaces
from app import pr as pr_module
from app import runner as runner_module
from app.db import init_db, session_scope
from app.models import Project, Story, StoryEvent, StoryStatus
from app.providers import Delta
from app.registry import UnknownModelError
from app.routers import stories as stories_router
from app.runner import (
    CONFLICT_REVIEW_MAX_DIFF_CHARS,
    CONFLICT_REVIEW_MAX_OUTPUT_TOKENS,
    MAX_CONFLICT_ROUNDS,
    StoryRunner,
    start_conflict_round,
)

LANDED = "a1b2c3d4e5f60718293a4b5c6d7e8f90"


def git(repo, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


class FakeGateway:
    """Scripted reviewer: records every call, yields one Delta."""

    def __init__(self, text: str = "VERDICT: APPROVED"):
        self.text = text
        self.calls: list[dict] = []

    async def stream_chat(self, model, messages, **kw):
        self.calls.append({"model": model, "messages": messages, **kw})
        yield Delta(text=self.text)


class NoCliRegistry:
    """Every model is a plain gateway model (no CLI provider, no effort flag)."""

    def resolve(self, model):
        raise UnknownModelError(model)


class Env:
    def __init__(self, tmp_path: Path, **project_fields):
        self.repo = tmp_path / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\ntwo\nthree\n")
        (self.repo / "b.txt").write_text("b\n")
        (self.repo / "c.txt").write_text("c\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        self.base = git(self.repo, "rev-parse", "HEAD").strip()
        self.engine = create_engine(
            f"sqlite:///{tmp_path / 'r.db'}", connect_args={"check_same_thread": False}
        )
        init_db(self.engine)
        self.gateway = FakeGateway()
        self.runner = StoryRunner(self.engine, gateway=self.gateway, registry=NoCliRegistry())  # type: ignore[arg-type]
        self.sid = "f" * 32
        wt, _, _ = workspaces.create(str(self.repo), self.sid)
        self.wt = wt
        (wt / "a.txt").write_text("ONE\ntwo\nthree\n")
        workspaces.commit(str(self.repo), self.sid, f"story {self.sid}: coder output")
        head = git(wt, "rev-parse", "HEAD").strip()
        with Session(self.engine) as db:
            project = Project(
                name="p", root=str(self.repo), verify_command="true", **project_fields
            )
            db.add(project)
            db.commit()
            db.add(
                Story(
                    id=self.sid,
                    title="s",
                    model="fake-model",
                    status=StoryStatus.LANDING,
                    project_id=project.id,
                    base_ref=self.base,
                    approved_sha=head,
                    train_batch_id="batch1",
                )
            )
            db.commit()

    def main_commit(self, path: str, text: str) -> None:
        (self.repo / path).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", f"story {LANDED}: coder output")

    def conflict(self, files: list[str], landed: list[str] | None = None) -> bool:
        with Session(self.engine) as db:
            story = db.get(Story, self.sid)
            return start_conflict_round(db, story, files, landed or [])

    def story(self) -> Story:
        with Session(self.engine) as db:
            story = db.get(Story, self.sid)
            db.expunge(story)
            return story

    def notes(self) -> list[dict]:
        with Session(self.engine) as db:
            rows = db.exec(
                select(StoryEvent).where(
                    StoryEvent.story_id == self.sid, StoryEvent.kind == "note"
                )
            ).all()
            return [json.loads(r.data) for r in rows]

    def round_notes(self) -> list[dict]:
        return [n for n in self.notes() if n.get("conflict_round") is True]

    def run(self) -> None:
        asyncio.run(self.runner._conflict_round(self.sid))


def stub_coder(monkeypatch, env: Env, resolved: dict[str, str], prompts: list[str]):
    async def fake(self, story_id, project_root, wt, prompt):
        prompts.append(prompt)
        for path, text in resolved.items():
            (Path(wt) / path).write_text(text)
        git(wt, "add", "-A")

    monkeypatch.setattr(StoryRunner, "_conflict_coder_round", fake)


def _take_in_notes(env: Env) -> list[dict]:
    with Session(env.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == env.sid)).all()
    return [json.loads(r.data) for r in rows if "conflict-round-take-in" in r.data]


def test_clean_merge_relands_without_a_coder(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    called: list[str] = []
    stub_coder(monkeypatch, env, {}, called)
    assert env.conflict(["a.txt"], ["x" * 32])
    assert env.story().land_state == "conflict_round:1"
    assert env.story().train_batch_id is None
    old_head = git(env.wt, "rev-parse", "HEAD").strip()

    env.run()

    (take_in,) = _take_in_notes(env)
    assert take_in["head_from"] == old_head
    assert take_in["head_to"] == git(env.wt, "rev-parse", "HEAD").strip()
    assert called == []
    assert land_calls == [(env.sid, StoryStatus.LANDING, "auto (conflict round)")]
    assert env.story().status == StoryStatus.DONE
    (note,) = env.round_notes()
    assert note["mode"] == "clean merge"
    assert note["files"] == ["a.txt"]
    assert note["landed_ids"] == [LANDED, "x" * 32] or note["landed_ids"] == [
        "x" * 32,
        LANDED,
    ] or set(note["landed_ids"]) == {LANDED, "x" * 32}
    assert note["reason"].startswith("conflict with a.txt after ")
    assert note["reason"].endswith("resolved automatically (clean merge) -> re-landing")
    # main is in the story branch and the base moved with it
    assert git(env.wt, "merge-base", "--is-ancestor", "main", "HEAD") == ""
    assert env.story().base_ref == git(env.repo, "rev-parse", "HEAD").strip()


def test_text_conflict_one_coder_round_with_both_sides_relands(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, prompts)
    assert env.conflict(["a.txt"])
    old_head = git(env.wt, "rev-parse", "HEAD").strip()

    env.run()

    (take_in,) = _take_in_notes(env)
    assert take_in["head_from"] == old_head
    assert take_in["head_to"] == git(env.wt, "rev-parse", "HEAD").strip()
    assert len(prompts) == 1
    assert "a.txt" in prompts[0]
    assert "ONE" in prompts[0] and "uno" in prompts[0]
    assert "keep both changes, touch nothing else" in prompts[0].lower()
    assert len(land_calls) == 1
    (note,) = env.round_notes()
    assert note["mode"] == "coder"
    assert note["files"] == ["a.txt"]
    assert LANDED in note["landed_ids"]
    assert env.sid not in note["landed_ids"]
    assert (env.wt / "a.txt").read_text() == "ONE and uno\ntwo\nthree\n"


def test_resolved_conflict_merge_is_pushed(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(env.repo, "remote", "add", "origin", str(bare))
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, [])
    assert env.conflict(["a.txt"])

    env.run()

    head = git(env.wt, "rev-parse", "HEAD").strip()
    ref = f"refs/heads/fubala-wip/{env.sid}"
    assert git(bare, "for-each-ref", "--format=%(objectname)", ref).strip() == head


@pytest.mark.parametrize("when", ["before", "during"])
def test_round_without_an_approval_parks_and_lands_nothing(
    tmp_path, monkeypatch, land_calls, when
):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, prompts)
    assert env.conflict(["a.txt"])

    def withdraw() -> None:
        with session_scope(env.engine) as db:
            db.get(Story, env.sid).approved_sha = None

    if when == "before":
        withdraw()
    else:
        coder = StoryRunner._conflict_coder_round

        async def withdrawing(self, *args):
            await coder(self, *args)
            withdraw()

        monkeypatch.setattr(StoryRunner, "_conflict_coder_round", withdrawing)

    env.run()

    assert len(prompts) == (0 if when == "before" else 1)
    assert land_calls == []
    story = env.story()
    assert (story.status, story.approved_sha) == (StoryStatus.HUMAN_REVIEW, None)
    assert story.error == finish.UNAPPROVED


def test_a_conflict_round_never_writes_an_approval(tmp_path):
    env = Env(tmp_path)
    with Session(env.engine) as db:
        story = db.get(Story, env.sid)
        story.approved_sha = None
        finish.record_approval(db, story, "a" * 40, "auto", conflict_round=True)
        assert story.approved_sha is None
    assert [n for n in env.notes() if n.get("approval")] == []


def test_coder_edit_outside_the_conflict_set_parks(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(
        monkeypatch,
        env,
        {"a.txt": "ONE and uno\ntwo\nthree\n", "c.txt": "drive-by\n"},
        [],
    )
    env.conflict(["a.txt"])

    env.run()

    story = env.story()
    assert land_calls == []
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "outside the conflict set" in story.error
    assert "c.txt" in story.error
    assert "a.txt" not in story.error.split("conflict set:")[1]
    (note,) = env.round_notes()
    assert "c.txt" in note["reason"]


def test_protected_conflict_file_parks(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path, protected_globs="a.txt")
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "both\ntwo\nthree\n"}, [])
    env.conflict(["a.txt"])

    env.run()

    assert land_calls == []
    assert env.story().status == StoryStatus.HUMAN_REVIEW
    assert "protected/frozen: a.txt" in env.story().error


def approve(env: Env, by: str) -> None:
    with Session(env.engine) as db:
        db.add(
            StoryEvent(
                story_id=env.sid,
                kind="status",
                data=json.dumps(
                    {"from": "human_review", "to": "landing", "approved_by": by, "landing": True}
                ),
            )
        )
        db.commit()


def test_human_approved_protected_conflict_relands(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path, protected_globs="a.txt")
    approve(env, "coordinator")
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, [])
    assert env.conflict(["a.txt"])

    env.run()

    assert len(land_calls) == 1
    (note,) = env.round_notes()
    assert note["guard_rule"].startswith("frozen")


def test_human_approved_frozen_conflict_parks(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path, frozen_globs="a.txt")
    approve(env, "coordinator")
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "both\ntwo\nthree\n"}, [])
    assert env.conflict(["a.txt"])

    env.run()

    assert land_calls == []
    assert env.story().status == StoryStatus.HUMAN_REVIEW
    assert "frozen: a.txt" in env.story().error
    assert env.round_notes()[0]["guard_rule"].startswith("frozen")


def test_auto_approved_protected_conflict_parks(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path, protected_globs="a.txt")
    approve(env, "auto (gate)")
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "both\ntwo\nthree\n"}, [])
    assert env.conflict(["a.txt"])

    env.run()

    assert land_calls == []
    assert "protected/frozen: a.txt" in env.story().error
    assert env.round_notes()[0]["guard_rule"].startswith("protected+frozen")


def test_conflict_round_approval_does_not_hide_human_approval(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path, protected_globs="a.txt")
    approve(env, "coordinator")
    approve(env, "auto (conflict round)")
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, [])
    assert env.conflict(["a.txt"])

    env.run()

    assert len(land_calls) == 1


def test_unresolved_marker_parks(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {}, [])  # the coder leaves the markers
    env.conflict(["a.txt"])

    env.run()

    assert land_calls == []
    assert env.story().status == StoryStatus.HUMAN_REVIEW
    assert "unresolved" in env.story().error


def test_third_conflict_parks_and_no_round_starts(tmp_path, monkeypatch, land_calls):
    assert MAX_CONFLICT_ROUNDS == 2
    env = Env(tmp_path)
    for _ in range(MAX_CONFLICT_ROUNDS):
        env.main_commit("b.txt", f"b {_}\n")
        assert env.conflict(["a.txt"])
        env.run()
        # the (stubbed) re-land put it back into landing, as a train would
        with Session(env.engine) as db:
            story = db.get(Story, env.sid)
            story.status = StoryStatus.LANDING
            db.add(story)
            db.commit()
    assert len(env.round_notes()) == 2

    with Session(env.engine) as db:
        story = db.get(Story, env.sid)
        assert start_conflict_round(db, story, ["a.txt"], []) is False
        train._bounce(db, story, "land failed: land conflict", {"reason": "x"})

    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.land_state is None
    assert len(env.round_notes()) == 2
    assert any("no more automatic conflict rounds" in (n.get("reason") or "") for n in env.notes())
    asyncio.run(env.runner._pickup_conflict_rounds())
    assert env.runner._conflict_tasks == {}


def test_pickup_resumes_a_pending_round_without_a_live_task(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed\n")
    env.conflict(["a.txt"])  # a restart: the state is in the DB, no task

    async def go():
        await env.runner._pickup_conflict_rounds()
        await asyncio.gather(*env.runner._conflict_tasks.values())

    asyncio.run(go())

    assert len(land_calls) == 1
    assert len(env.round_notes()) == 1


def test_per_pr_poller_branch_starts_a_round(tmp_path, monkeypatch):
    """A confirmed `mergeable: False` hands the story to a conflict round
    (stub PR info: a real Gitea conflict cannot be built in this fixture)."""
    env = Env(tmp_path)
    with Session(env.engine) as db:
        story = db.get(Story, env.sid)
        story.train_batch_id = None
        story.pr_index = 7
        story.pr_url = "http://gitea/pr/7"
        story.land_state = f"{runner_module._LAND_CONFLICT}:2000-01-01T00:00:00+00:00"
        project = db.get(Project, story.project_id)
        project.pr_api_base = "http://gitea"
        project.pr_repo = "acme/app"
        project.pr_token_file = str(tmp_path / "tok")
        db.add_all([story, project])
        db.commit()
        approved = story.approved_sha
    (tmp_path / "tok").write_text("t\n")

    class Forge:
        def get_pull(self, *a, **k):
            return {"merged": False, "state": "open", "mergeable": False, "head_sha": approved}

        def combined_status(self, *a, **k):
            return "pending"

        def status_description(self, *a, **k):
            return None

    import app.forge as forge_module

    monkeypatch.setattr(forge_module, "forge_for", lambda project: Forge())
    with Session(env.engine) as db:
        runner_module._watch_one_landing(db, db.get(Story, env.sid))

    story = env.story()
    assert story.status == StoryStatus.LANDING
    assert story.land_state == "conflict_round:1"
    assert story.pr_index is None


@pytest.mark.usefixtures("stub_proof")
def test_train_flush_conflict_starts_a_round_instead_of_parking(tmp_path):
    """The `_flush` hook: a member that conflicts with the batch base stays
    in LANDING (conflict_round:1, out of the batch) instead of bouncing to
    the gate."""
    env = Env(tmp_path)
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(origin))
    git(env.repo, "remote", "add", "origin", str(origin))
    env.main_commit("a.txt", "uno\ntwo\nthree\n")  # same line as the story
    git(env.repo, "push", "-q", "origin", "main")
    git(env.repo, "push", "-q", "origin", f"fubala/{env.sid}")
    with Session(env.engine) as db:
        story = db.get(Story, env.sid)
        project = db.get(Project, story.project_id)
        batch = train.TrainBatch(
            id="batch1", project_id=project.id, story_ids=json.dumps([env.sid])
        )
        db.add(batch)
        db.commit()
        train._flush(db, project, batch)

    story = env.story()
    assert story.status == StoryStatus.LANDING
    assert story.land_state == "conflict_round:1"
    assert story.train_batch_id is None
    assert story.error is None


def set_rules(env: Env, rules: list[dict]) -> None:
    with Session(env.engine) as db:
        project = db.exec(select(Project)).one()
        project.regenerate_on_conflict = json.dumps(rules)
        db.add(project)
        db.commit()


def test_regenerate_only_conflict_runs_command_without_coder(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    set_rules(env, [{"glob": "a.txt", "command": "printf 'generated\\n' > a.txt"}])
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {}, prompts)
    env.conflict(["a.txt"])

    env.run()

    assert prompts == []
    assert (env.wt / "a.txt").read_text() == "generated\n"
    assert len(land_calls) == 1
    (note,) = env.round_notes()
    assert note["mode"] == "regenerate"
    assert note["files"] == ["a.txt"]


def test_regenerate_command_failure_parks_with_output(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    set_rules(env, [{"glob": "a.txt", "command": "echo boom-output; exit 3"}])
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {}, prompts)
    env.conflict(["a.txt"])

    env.run()

    story = env.story()
    assert land_calls == [] and prompts == []
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "regenerate command failed (exit 3)" in story.error
    assert "boom-output" in story.error
    (note,) = env.round_notes()
    assert "exit 3" in note["reason"] and "boom-output" in note["reason"]


def test_mixed_conflict_sends_only_non_matching_paths_to_coder(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    (env.wt / "b.txt").write_text("b story\n")
    workspaces.commit(str(env.repo), env.sid, f"story {env.sid}: more")
    set_rules(env, [{"glob": "a.txt", "command": "printf 'generated\\n' > a.txt"}])
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    env.main_commit("b.txt", "b main\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {"b.txt": "b both\n"}, prompts)
    env.conflict(["a.txt", "b.txt"])

    env.run()

    assert len(prompts) == 1
    assert "- b.txt" in prompts[0] and "- a.txt" not in prompts[0]
    assert (env.wt / "a.txt").read_text() == "generated\n"
    assert len(land_calls) == 1
    (note,) = env.round_notes()
    assert note["mode"] == "regenerate+coder"
    assert sorted(note["files"]) == ["a.txt", "b.txt"]


def test_reviewer_rejecting_a_dropped_hunk_parks_at_the_gate(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    env.gateway.text = "No.\nVERDICT: REJECTED - drops story hunk"
    stub_coder(monkeypatch, env, {"a.txt": "uno\ntwo\nthree\n"}, [])
    env.conflict(["a.txt"])

    env.run()

    story = env.story()
    assert land_calls == []
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "conflict review rejected: drops story hunk" in story.error
    (call,) = env.gateway.calls
    prompt = call["messages"][-1]["content"]
    assert "+ONE" in prompt and "-one" in prompt


def test_reviewer_approval_relands_with_the_output_cap(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, [])
    env.conflict(["a.txt"])

    env.run()

    assert len(land_calls) == 1
    assert env.story().approved_by == "auto (conflict round)"
    (call,) = env.gateway.calls
    assert call["max_output_tokens"] == CONFLICT_REVIEW_MAX_OUTPUT_TOKENS


def test_unparsable_verdict_parks(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    env.gateway.text = "looks fine"

    env.conflict(["a.txt"])
    env.run()

    assert land_calls == []
    assert "conflict review rejected: no verdict" in env.story().error


def _age_pending_note(env: Env, seconds: int) -> None:
    from datetime import timedelta

    with Session(env.engine) as db:
        for row in db.exec(select(StoryEvent).where(StoryEvent.story_id == env.sid)).all():
            if "conflict_round_pending" in row.data:
                row.created_at = row.created_at - timedelta(seconds=seconds)
                db.add(row)
        db.commit()


def test_stalled_round_past_the_deadline_is_parked_and_its_task_cancelled(
    tmp_path, monkeypatch
):
    env = Env(tmp_path)
    env.conflict(["a.txt"])
    _age_pending_note(env, runner_module.CONFLICT_ROUND_DEADLINE_S + 60)
    killed: list[str] = []
    monkeypatch.setattr(runner_module.procs, "kill_story", lambda sid: killed.append(sid) or 0)

    async def go():
        async def never():
            await asyncio.sleep(3600)

        task = asyncio.create_task(never())
        env.runner._conflict_tasks[env.sid] = task
        await env.runner._pickup_conflict_rounds()
        await asyncio.sleep(0)
        return task

    task = asyncio.run(go())
    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "conflict round exceeded" in (story.error or "")
    assert "coder part" in story.error and "verify 0 s" in story.error
    assert task.cancelled()
    assert killed == [env.sid]
    assert any(n.get("outcome") == "parked" for n in env.round_notes())


def _add_marker(env: Env, data: dict, age_s: int = 0) -> None:
    from datetime import timedelta

    with Session(env.engine) as db:
        row = StoryEvent(story_id=env.sid, kind="note", data=json.dumps(data))
        row.created_at = row.created_at - timedelta(seconds=age_s)
        db.add(row)
        db.commit()


def _pickup_with_stuck_task(env: Env, monkeypatch) -> asyncio.Task:
    monkeypatch.setattr(runner_module.procs, "kill_story", lambda sid: 0)

    async def go():
        async def never():
            await asyncio.sleep(3600)

        task = asyncio.create_task(never())
        env.runner._conflict_tasks[env.sid] = task
        await env.runner._pickup_conflict_rounds()
        await asyncio.sleep(0)
        task.cancel()
        return task

    return asyncio.run(go())


CODER_DONE = {"conflict_round_coder_done": True, "coder_elapsed_s": 3000, "by": "fubala"}


def test_verify_phase_past_the_old_cap_is_not_parked(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.conflict(["a.txt"])
    _age_pending_note(env, 4000)
    _add_marker(env, CODER_DONE, 1100)
    _add_marker(
        env,
        {"conflict_round_verify_started": True, "verify_timeout_s": 1800, "by": "fubala"},
        1000,
    )
    monkeypatch.setattr(StoryRunner, "_run_conflict_round", lambda self, sid: asyncio.sleep(0))

    task = _pickup_with_stuck_task(env, monkeypatch)

    assert env.story().status == StoryStatus.LANDING
    assert task.cancelled() and env.round_notes() == []  # only our own cancel


def test_slot_wait_after_coder_done_has_no_cap(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.conflict(["a.txt"])
    _age_pending_note(env, 4000)
    _add_marker(env, CODER_DONE, 3000)

    _pickup_with_stuck_task(env, monkeypatch)

    assert env.story().status == StoryStatus.LANDING
    assert env.round_notes() == []


def test_verify_past_timeout_plus_grace_parks_with_both_elapsed(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.conflict(["a.txt"])
    _age_pending_note(env, 6000)
    _add_marker(env, CODER_DONE, 4000)
    age = 1800 + runner_module.CONFLICT_ROUND_VERIFY_GRACE_S + 60
    _add_marker(
        env,
        {"conflict_round_verify_started": True, "verify_timeout_s": 1800, "by": "fubala"},
        age,
    )

    task = _pickup_with_stuck_task(env, monkeypatch)

    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "in the verify part (coder 3000 s, verify " in story.error
    assert "exceeded 2700 s" in story.error
    assert task.cancelled()
    (note,) = env.round_notes()
    assert note["timed_out_part"] == "verify"
    assert note["coder_elapsed_s"] == 3000
    assert age <= note["verify_elapsed_s"] <= age + 5


def test_markers_bracket_the_slot_and_carry_the_verify_timeout(
    tmp_path, monkeypatch, land_calls
):
    from contextlib import asynccontextmanager

    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    env.conflict(["a.txt"])
    order: list[tuple] = []

    def kinds() -> list[str]:
        return [
            "coder_done" if "conflict_round_coder_done" in n else "verify_started"
            for n in env.notes()
            if "conflict_round_coder_done" in n or "conflict_round_verify_started" in n
        ]

    @asynccontextmanager
    async def slot(self, story_id):
        order.append(("slot enter", kinds()))
        yield
        order.append(("slot exit", kinds()))

    def fake_verify(wt, command, timeout, *rest, **kw):
        order.append(("verify", kinds(), timeout))
        return 0, "ok"

    monkeypatch.setattr(StoryRunner, "_test_slot", slot)
    monkeypatch.setattr(runner_module, "_run_verify_command", fake_verify)

    env.run()

    assert order[0] == ("slot enter", ["coder_done"])
    verify = order[1]
    assert verify[1] == ["coder_done", "verify_started"]
    assert order[2][0] == "slot exit"
    (started,) = [n for n in env.notes() if n.get("conflict_round_verify_started")]
    assert started["verify_timeout_s"] == int(verify[2])


def test_dirty_half_merge_records_the_abort_fallback(tmp_path, monkeypatch, land_calls):
    """`git merge --abort` refuses a half merge whose cleanly merged file is
    dirty; the fallback runs and is recorded on the story."""
    env = Env(tmp_path)
    env.main_commit("a.txt", "main\ntwo\nthree\n")
    env.main_commit("b.txt", "b main\n")
    subprocess.run(
        ["git", "-C", str(env.wt), "merge", "--no-commit", "main"], capture_output=True
    )
    assert workspaces.merge_in_progress(env.wt)
    (env.wt / "b.txt").write_text("dirty\n")
    env.conflict(["a.txt"])
    stub_coder(monkeypatch, env, {"a.txt": "ONE main\ntwo\nthree\n"}, [])
    real = workspaces._git

    def refuse(wt, *args, **kw):
        if args[:2] == ("merge", "--abort"):
            raise workspaces.WorkspaceError("Entry b.txt not uptodate. Cannot merge.")
        return real(wt, *args, **kw)

    monkeypatch.setattr(workspaces, "_git", refuse)

    async def go():
        await env.runner._pickup_conflict_rounds()
        await asyncio.gather(*env.runner._conflict_tasks.values())

    asyncio.run(go())
    fallbacks = [n for n in env.notes() if "abort_merge_fallback" in n]
    assert len(fallbacks) == 1 and "not uptodate" in fallbacks[0]["error"]
    story = env.story()
    assert story.status == StoryStatus.DONE or story.error


def test_orphan_sweep_parks_prless_landing_rows(tmp_path):
    from datetime import timedelta

    from app.models import utcnow
    from app.schemas import as_utc_iso

    env = Env(tmp_path)
    stale = as_utc_iso(utcnow() - timedelta(seconds=600))
    fresh = as_utc_iso(utcnow())
    with Session(env.engine) as db:
        base = db.get(Story, env.sid)
        pid = base.project_id
        base.train_batch_id = None
        db.add(base)
        for sid, state in (
            ("2" * 32, f"approving:{stale}:1:x"),
            ("3" * 32, f"approving:{fresh}:1:x"),
            ("4" * 32, "conflict_round:1"),
        ):
            db.add(
                Story(
                    id=sid, title="o", model="m", status=StoryStatus.LANDING,
                    project_id=pid, land_state=state,
                )
            )
        db.commit()
    asyncio.run(env.runner._park_landing_orphans())
    with Session(env.engine) as db:
        got = {s.id: s for s in db.exec(select(Story)).all()}
    for sid in (env.sid, "2" * 32):
        assert got[sid].status == StoryStatus.HUMAN_REVIEW
        assert "landing without a pull request" in got[sid].error
        assert got[sid].land_state is None
    assert got["3" * 32].status == StoryStatus.LANDING
    assert got["4" * 32].status == StoryStatus.LANDING


# ---- unrecognized_model in the coder round: probable Max limit ------------

MAX_MODEL = "claude-max/claude-fable-5-2"
UNRECOGNIZED_MODEL_REASON = "headless exit 1: " + (
    Path(__file__).parent / "fixtures" / "claude_max_unrecognized_model_20261118.txt"
).read_text().strip()


class MaxRegistry:
    """MAX_MODEL is configured on a claude_code provider; nothing else is."""

    def resolve(self, model):
        if model != MAX_MODEL:
            raise UnknownModelError(model)
        provider = SimpleNamespace(
            kind="claude_code", id="claude-max", base_url=None, limit_reset_tz="UTC"
        )
        return SimpleNamespace(provider=provider, canonical=model)

    def effective_key(self, provider):
        return "tok"


def unrecognized_model_env(tmp_path, monkeypatch, model: str = MAX_MODEL) -> Env:
    """A pending text-conflict round whose coder session ends with the
    unrecognized_model exit."""
    env = Env(tmp_path)
    if model == MAX_MODEL:
        env.runner.registry = MaxRegistry()  # type: ignore[assignment]
    with Session(env.engine) as db:
        story = db.get(Story, env.sid)
        story.model = model
        db.add(story)
        db.commit()
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    monkeypatch.setattr(
        runner_module.headless_exec,
        "run_code_stage",
        lambda **kw: runner_module.headless_exec.HeadlessOutcome(
            outcome="transient",
            reason=UNRECOGNIZED_MODEL_REASON,
            transient_kind="unrecognized_model",
        ),
    )
    assert env.conflict(["a.txt"])
    return env


def test_unrecognized_model_holds_the_round_and_pickup_waits_for_the_hold(
    tmp_path, monkeypatch, land_calls
):
    env = unrecognized_model_env(tmp_path, monkeypatch)

    asyncio.run(env.runner._run_conflict_round(env.sid))

    story = env.story()
    assert story.status == StoryStatus.LANDING
    assert (story.land_state or "").startswith(runner_module.CONFLICT_ROUND_PREFIX)
    assert [h["provider_id"] for h in env.runner.provider_holds()] == ["claude-max"]
    assert env.round_notes() == []
    assert land_calls == []
    with Session(env.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(
                StoryEvent.story_id == env.sid, StoryEvent.kind == "status"
            )
        ).all()
    last = json.loads(rows[-1].data)
    assert (last["from"], last["to"], last["landing"]) == ("landing", "landing", True)
    assert last["provider"] == {"unrecognized_model": True, "model": MAX_MODEL}

    async def pickup() -> int:
        await env.runner._pickup_conflict_rounds()
        tasks = list(env.runner._conflict_tasks.values())
        await asyncio.gather(*tasks)
        return len(tasks)

    assert asyncio.run(pickup()) == 0  # held: no task
    assert env.runner.clear_provider_hold("claude-max")
    assert asyncio.run(pickup()) == 1
    # the retried round hit the same exit: held again, still not parked
    assert env.story().status == StoryStatus.LANDING
    assert [h["provider_id"] for h in env.runner.provider_holds()] == ["claude-max"]
    assert env.round_notes() == []


def test_unrecognized_model_during_a_real_hold_keeps_the_round_and_the_hold(
    tmp_path, monkeypatch, land_calls
):
    env = unrecognized_model_env(tmp_path, monkeypatch)
    until = env.runner.set_provider_hold("claude-max", None, "rate limit: resets 3pm")
    # more exits than the streak bound: none counts during a real hold
    for _ in range(4):
        asyncio.run(env.runner._run_conflict_round(env.sid))

    story = env.story()
    assert story.status == StoryStatus.LANDING
    assert (story.land_state or "").startswith(runner_module.CONFLICT_ROUND_PREFIX)
    assert env.runner._provider_holds["claude-max"] == (until, "rate limit: resets 3pm")
    assert env.round_notes() == []
    assert land_calls == []


def test_unrecognized_model_fourth_in_a_row_parks_the_round(
    tmp_path, monkeypatch, land_calls
):
    env = unrecognized_model_env(tmp_path, monkeypatch)
    for _ in range(3):
        asyncio.run(env.runner._run_conflict_round(env.sid))
        assert env.story().status == StoryStatus.LANDING
        assert env.runner.clear_provider_hold("claude-max")

    asyncio.run(env.runner._run_conflict_round(env.sid))

    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.land_state is None
    assert (story.error or "").startswith("land failed: conflict round crashed")
    assert "unrecognized_model" in (story.error or "")
    assert env.runner.provider_holds() == []
    (note,) = env.round_notes()
    assert note["outcome"] == "parked"


def test_unrecognized_model_on_an_unlisted_model_parks_without_a_hold(
    tmp_path, monkeypatch, land_calls
):
    env = unrecognized_model_env(tmp_path, monkeypatch, model="claude-max/claude-nope-9")

    asyncio.run(env.runner._run_conflict_round(env.sid))

    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert (story.error or "").startswith("land failed: conflict round crashed")
    assert env.runner.provider_holds() == []
    (note,) = env.round_notes()
    assert note["outcome"] == "parked"


def _pause(env: Env, on: bool = True) -> None:
    with Session(env.engine) as db:
        project = db.exec(select(Project)).one()
        project.landing_paused = on
        project.landing_pause_reason = "post-merge red" if on else None
        project.landing_paused_at = runner_module.utcnow() if on else None
        db.add(project)
        db.commit()


def _fields(env: Env) -> tuple:
    s = env.story()
    return (s.approved_by, s.base_ref, s.land_state, s.verify_result, s.error)


def _pause_notes(env: Env) -> list[dict]:
    return [n for n in env.notes() if n.get("land_paused")]


def test_paused_project_leaves_the_round_untouched_and_notes_once(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    stub_coder(monkeypatch, env, {}, [])
    assert env.conflict(["a.txt"], ["x" * 32])
    before = _fields(env)
    _pause(env)

    env.run()
    env.run()

    assert _fields(env) == before
    assert land_calls == []
    assert len(_pause_notes(env)) == 1
    assert env.round_notes() == []
    assert env.story().status == StoryStatus.LANDING


def test_pause_at_the_land_call_restores_the_fields(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    stub_coder(monkeypatch, env, {}, [])
    assert env.conflict(["a.txt"], ["x" * 32])
    before = _fields(env)

    def pausing_land(engine, tasks, db, story, prev, by, **kw):
        _pause(env)
        raise stories_router.HTTPException(status_code=409, detail="landing paused: red")

    monkeypatch.setattr(stories_router, "_land_executed_story", pausing_land)
    env.run()

    assert _fields(env) == before
    assert env.story().status == StoryStatus.LANDING
    assert len(_pause_notes(env)) == 1
    assert env.round_notes() == []
    assert not any("land failed" in n.get("reason", "") for n in env.notes())


def test_pause_found_before_the_final_block_changes_nothing(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    stub_coder(monkeypatch, env, {}, [])
    assert env.conflict(["a.txt"], ["x" * 32])
    before = _fields(env)
    real_review = env.runner._conflict_delta_review

    async def pausing_review(*a, **kw):
        _pause(env)
        return await real_review(*a, **kw)

    monkeypatch.setattr(env.runner, "_conflict_delta_review", pausing_review)
    env.run()

    assert _fields(env) == before
    assert land_calls == []
    assert env.round_notes() == []
    assert len(_pause_notes(env)) == 1


def test_paused_text_conflict_runs_no_coder_and_leaves_the_worktree(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, prompts)
    assert env.conflict(["a.txt"])
    before = _fields(env)
    head = git(env.wt, "rev-parse", "HEAD").strip()
    _pause(env)

    env.run()
    env.run()

    assert prompts == []
    assert land_calls == []
    assert _fields(env) == before
    assert git(env.wt, "rev-parse", "HEAD").strip() == head
    assert env.round_notes() == []
    assert len(_pause_notes(env)) == 1


def test_round_lands_after_a_green_post_merge_run_clears_the_pause(
    tmp_path, monkeypatch, land_calls
):
    env = Env(
        tmp_path, post_merge_command="exit 1", post_merge_on_red="pause_landing"
    )
    env.main_commit("b.txt", "b changed on main\n")
    stub_coder(monkeypatch, env, {}, [])
    assert env.conflict(["a.txt"], ["x" * 32])
    with Session(env.engine) as db:
        pid = db.exec(select(Project)).one().id
    asyncio.run(env.runner._post_merge_run(pid))
    with Session(env.engine) as db:
        assert db.get(Project, pid).landing_paused
    env.run()
    assert land_calls == []
    assert len(_pause_notes(env)) == 1

    with Session(env.engine) as db:
        project = db.get(Project, pid)
        project.post_merge_command = "true"
        db.add(project)
        db.commit()
    asyncio.run(env.runner._post_merge_run(pid))
    with Session(env.engine) as db:
        assert not db.get(Project, pid).landing_paused
    env.run()

    assert land_calls == [(env.sid, StoryStatus.LANDING, "auto (conflict round)")]
    assert env.story().status == StoryStatus.DONE


def _scope_env(tmp_path, monkeypatch, path: str, prior: dict | None = None):
    """An add/add conflict on `path`, resolved by the coder stub; returns the
    env and the list of commands the fake verify runner receives."""
    env = Env(tmp_path)
    env.main_commit("b.txt", "b2\n")
    (env.wt / path).parent.mkdir(parents=True, exist_ok=True)
    (env.wt / path).write_text("story\n")
    workspaces.commit(str(env.repo), env.sid, f"story {env.sid}: more")
    (env.repo / path).parent.mkdir(parents=True, exist_ok=True)
    env.main_commit(path, "main\n")
    with Session(env.engine) as db:
        project = db.exec(select(Project)).one()
        project.test_command = "pytest -q"
        story = db.get(Story, env.sid)
        story.verify_result = json.dumps(prior if prior is not None else {"passed": True})
        db.add(project)
        db.add(story)
        db.commit()
    stub_coder(monkeypatch, env, {path: "both\n"}, [])
    assert env.conflict([path])
    return env


def _fake_slot(monkeypatch, rcs: list[int]) -> list[str]:
    from contextlib import asynccontextmanager

    commands: list[str] = []

    @asynccontextmanager
    async def slot(self, story_id):
        yield

    def fake_verify(wt, command, timeout, *rest, **kw):
        commands.append(command)
        return rcs[min(len(commands), len(rcs)) - 1], "out"

    monkeypatch.setattr(StoryRunner, "_test_slot", slot)
    monkeypatch.setattr(runner_module, "_run_verify_command", fake_verify)
    return commands


def test_test_only_conflict_verifies_just_the_touched_tests(tmp_path, monkeypatch, land_calls):
    env = _scope_env(tmp_path, monkeypatch, "tests/test_a.py")
    commands = _fake_slot(monkeypatch, [0])
    env.run()
    assert commands == ["pytest -q tests/test_a.py"]
    assert len(land_calls) == 1
    result = json.loads(env.story().verify_result)
    assert result["scope"] == "touched"
    assert result["tests"] == ["tests/test_a.py"]
    assert result["command"] == "pytest -q tests/test_a.py"
    assert result["attempts"] == 1


def test_source_conflict_verifies_the_full_suite(tmp_path, monkeypatch, land_calls):
    env = _scope_env(tmp_path, monkeypatch, "src/mod.py")
    commands = _fake_slot(monkeypatch, [0])
    env.run()
    assert commands == ["true"]
    assert len(land_calls) == 1
    result = json.loads(env.story().verify_result)
    assert result["scope"] == "full"
    assert "tests" not in result


def test_test_only_conflict_without_a_green_prior_run_is_full(tmp_path, monkeypatch, land_calls):
    env = _scope_env(tmp_path, monkeypatch, "tests/test_a.py", prior={"passed": False})
    commands = _fake_slot(monkeypatch, [0])
    env.run()
    assert commands == ["true"]


def test_verify_timeout_retries_once_then_lands(tmp_path, monkeypatch, land_calls):
    env = _scope_env(tmp_path, monkeypatch, "src/mod.py")
    commands = _fake_slot(monkeypatch, [124, 0])
    env.run()
    assert len(commands) == 2
    assert len(land_calls) == 1
    assert json.loads(env.story().verify_result)["attempts"] == 2
    assert len([n for n in env.notes() if n.get("conflict_round_verify_retry")]) == 1


def test_verify_timeout_twice_parks_after_two_runs(tmp_path, monkeypatch, land_calls):
    env = _scope_env(tmp_path, monkeypatch, "src/mod.py")
    commands = _fake_slot(monkeypatch, [124, 124])
    env.run()
    assert len(commands) == 2
    assert land_calls == []
    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "verify red" in (story.error or "")


def _big_text(tag: str) -> str:
    return "".join(f"{tag} line {i}\n" for i in range(2000))


def _review_delta(env: Env) -> str:
    (start,) = [n for n in env.notes() if n.get("conflict_round_start_head")]
    delta, _ = workspaces.conflict_review_delta(
        str(env.repo), env.sid, start["conflict_round_start_head"], ["a.txt"]
    )
    return delta


def test_stale_base_reviews_only_the_resolution(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("big.txt", _big_text("first"))
    git(env.wt, "merge", "-q", "--no-edit", "main")  # base_ref stays at the old fork
    env.main_commit("big2.txt", _big_text("second"))
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, [])
    env.conflict(["a.txt"])

    env.run()

    assert env.story().error is None
    assert len(land_calls) == 1
    (call,) = env.gateway.calls
    prompt = call["messages"][-1]["content"]
    assert "big.txt" not in prompt and "big2.txt" not in prompt
    delta = _review_delta(env)
    assert [x for x in delta.splitlines() if x.startswith("diff --git")] == [
        "diff --git a/a.txt b/a.txt"
    ]
    assert len(delta) < CONFLICT_REVIEW_MAX_DIFF_CHARS


def test_coder_edit_of_a_clean_file_is_in_the_review_delta(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(
        monkeypatch,
        env,
        {"a.txt": "ONE and uno\ntwo\nthree\n", "c.txt": "drive-by\n"},
        [],
    )
    env.conflict(["a.txt"])

    env.run()

    delta = _review_delta(env)
    assert "diff --git a/c.txt b/c.txt" in delta and "+drive-by" in delta


def test_a_large_resolution_parks_without_a_review(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    stub_coder(monkeypatch, env, {"a.txt": _big_text("resolved")}, [])
    env.conflict(["a.txt"])

    env.run()

    assert land_calls == []
    assert env.gateway.calls == []
    assert env.story().status == StoryStatus.HUMAN_REVIEW
    assert env.story().error == (
        "land failed: conflict review skipped: delta too large "
        f"(cap {CONFLICT_REVIEW_MAX_DIFF_CHARS} chars; large resolutions always "
        "park for a human)"
    )


def test_a_large_story_diff_is_truncated_and_reviewed(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path)
    (env.wt / "a.txt").write_text("ONE\ntwo\nthree\n" + _big_text("story"))
    workspaces.commit(str(env.repo), env.sid, f"story {env.sid}: coder output")
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    resolved = "ONE and uno\ntwo\nthree\n" + _big_text("story")
    stub_coder(monkeypatch, env, {"a.txt": resolved}, [])
    env.conflict(["a.txt"])

    env.run()

    assert env.story().error is None
    assert len(land_calls) == 1
    (call,) = env.gateway.calls
    prompt = call["messages"][-1]["content"]
    story_diff, resolution = prompt.split("## Committed resolution", 1)
    assert "[... truncated ...]" in story_diff
    assert "story line 1999" not in story_diff
    assert "+ONE and uno" in resolution
    assert "[... truncated ...]" not in resolution
    assert len(_review_delta(env)) < CONFLICT_REVIEW_MAX_DIFF_CHARS


def test_clean_merge_is_reviewed_with_an_empty_delta(tmp_path, land_calls):
    env = Env(tmp_path)
    env.main_commit("b.txt", "b changed on main\n")
    env.conflict(["a.txt"])

    env.run()

    assert _review_delta(env) == ""
    (call,) = env.gateway.calls
    assert "automatic merge was committed unchanged" in call["messages"][-1]["content"]
    assert len(land_calls) == 1


def test_rerun_after_the_merge_commit_still_reviews_the_resolution(
    tmp_path, monkeypatch, land_calls
):
    env = Env(tmp_path)
    env.main_commit("a.txt", "uno\ntwo\nthree\n")
    prompts: list[str] = []
    stub_coder(monkeypatch, env, {"a.txt": "ONE and uno\ntwo\nthree\n"}, prompts)
    env.conflict(["a.txt"])

    def restart(*args, **kw):
        raise RuntimeError("restart")

    with monkeypatch.context() as m:
        m.setattr(runner_module, "_run_verify_command", restart)
        with pytest.raises(RuntimeError, match="restart"):
            env.run()

    env.run()

    assert len(prompts) == 1
    assert len(land_calls) == 1
    (call,) = env.gateway.calls
    prompt = call["messages"][-1]["content"]
    assert "committed unchanged" not in prompt
    _, resolution = prompt.split("## Committed resolution", 1)
    assert "+ONE and uno" in resolution


# ---- the old head's CI run --------------------------------------------------


def _pr_env(tmp_path, monkeypatch, statuses: list, land_calls, **story_fields):
    """A project with a PR configuration; each poll takes the next status (the
    last one repeats). Returns (env, polls as (head, lands so far))."""
    token = tmp_path / "token"
    token.write_text("t\n")
    env = Env(
        tmp_path, pr_api_base="https://forge.test", pr_repo="o/r",
        pr_token_file=str(token),
    )
    env.main_commit("b.txt", "b changed on main\n")
    with session_scope(env.engine) as db:
        story = db.get(Story, env.sid)
        story.pushed_sha = story.approved_sha
        for key, value in story_fields.items():
            setattr(story, key, value)
    polls: list[tuple] = []

    def find(base, repo, token, head, timeout=None):
        polls.append((head, len(land_calls)))
        return 41

    def run(base, repo, token, run_id, timeout=None):
        status = statuses.pop(0) if len(statuses) > 1 else statuses[0]
        if isinstance(status, Exception):
            raise status
        return {"status": status}

    monkeypatch.setattr(pr_module, "find_latest_workflow_run", find)
    monkeypatch.setattr(pr_module, "workflow_run", run)
    monkeypatch.setattr(runner_module, "CONFLICT_ROUND_RUN_WAIT_POLL_S", 0, raising=False)
    env.conflict(["a.txt"])
    return env, polls


def _wait_notes(env: Env) -> list[dict]:
    return [n for n in env.notes() if n.get("conflict_round_run_wait")]


@pytest.mark.parametrize("busy", ["queued", "in_progress"])
def test_round_pushes_only_after_the_old_run_ended(tmp_path, monkeypatch, land_calls, busy):
    env, polls = _pr_env(tmp_path, monkeypatch, [busy, busy, "completed"], land_calls)

    env.run()

    assert [lands for _, lands in polls] == [0, 0, 0]
    assert len(land_calls) == 1
    assert len(_wait_notes(env)) == 1


def test_round_waits_for_the_run_of_the_remote_head(tmp_path, monkeypatch, land_calls):
    env, polls = _pr_env(
        tmp_path, monkeypatch, ["in_progress", "completed"], land_calls, pushed_sha=None
    )
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(env.repo, "remote", "add", "origin", str(bare))
    head = git(env.wt, "rev-parse", "HEAD").strip()
    git(env.wt, "push", "-q", "origin", f"HEAD:refs/heads/fubala/{env.sid}")

    env.run()

    assert polls == [(head, 0), (head, 0)]
    assert len(land_calls) == 1


def break_get_url(monkeypatch, failures: int = 10**6) -> list[int]:
    """The next `failures` `remote get-url origin` calls fail; returns the hits."""
    real, hits = workspaces._git, []

    def fake(root, *args, **kwargs):
        if args == ("remote", "get-url", "origin") and len(hits) < failures:
            hits.append(1)
            raise workspaces.WorkspaceError("git failed: timed out")
        return real(root, *args, **kwargs)

    monkeypatch.setattr(workspaces, "_git", fake)
    return hits


def test_unreadable_origin_still_waits_for_the_remote_head(tmp_path, monkeypatch, land_calls):
    env, polls = _pr_env(tmp_path, monkeypatch, ["completed"], land_calls, pushed_sha=None)
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(env.repo, "remote", "add", "origin", str(bare))
    head = git(env.wt, "rev-parse", "HEAD").strip()
    git(env.wt, "push", "-q", "origin", f"HEAD:refs/heads/fubala/{env.sid}")
    hits = break_get_url(monkeypatch, 1)

    asyncio.run(env.runner._wait_for_old_run(env.sid, str(env.repo), None))

    assert hits
    assert polls == [(head, 0)]


def test_round_pushes_at_the_wait_cap_and_says_so(tmp_path, monkeypatch, land_calls):
    assert runner_module.CONFLICT_ROUND_RUN_WAIT_CAP_S == 7200
    monkeypatch.setattr(runner_module, "CONFLICT_ROUND_RUN_WAIT_CAP_S", 0)
    env, _ = _pr_env(tmp_path, monkeypatch, ["in_progress"], land_calls)

    env.run()

    assert len(land_calls) == 1
    assert any("did not end within 0 s" in n.get("reason", "") for n in env.notes())


@pytest.mark.parametrize("error, polled", [
    (forge_errors.TransientPullRequestError("502"), 2),
    (forge_errors.PullRequestError("403"), 1),
])
def test_only_a_transient_forge_error_is_retried(
    tmp_path, monkeypatch, land_calls, error, polled
):
    env, polls = _pr_env(tmp_path, monkeypatch, [error, "completed"], land_calls)

    env.run()

    assert len(polls) == polled
    assert len(land_calls) == 1


def test_a_round_waiting_past_the_verify_cap_is_not_parked(tmp_path, monkeypatch):
    env = Env(tmp_path)
    env.conflict(["a.txt"])
    _age_pending_note(env, 12000)
    _add_marker(env, CODER_DONE, 11000)
    _add_marker(
        env,
        {"conflict_round_verify_started": True, "verify_timeout_s": 1800, "by": "fubala"},
        10000,
    )
    _add_marker(env, {"conflict_round_run_wait": True, "by": "fubala"}, 7000)
    monkeypatch.setattr(StoryRunner, "_run_conflict_round", lambda self, sid: asyncio.sleep(0))

    _pickup_with_stuck_task(env, monkeypatch)

    assert env.story().status == StoryStatus.LANDING
    assert env.round_notes() == []


def test_unreadable_origin_parks_the_round_and_lands_nothing(tmp_path, monkeypatch, land_calls):
    env = Env(tmp_path, delivery="push")
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    git(env.repo, "remote", "add", "origin", str(bare))
    env.main_commit("b.txt", "b changed on main\n")
    assert env.conflict(["a.txt"])
    head = git(env.wt, "rev-parse", "HEAD")
    hits = break_get_url(monkeypatch, 1)

    asyncio.run(env.runner._run_conflict_round(env.sid))

    assert hits
    story = env.story()
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert "cannot tell whether origin exists: git failed: timed out" in story.error
    assert land_calls == []
    assert git(env.wt, "rev-parse", "HEAD") == head
