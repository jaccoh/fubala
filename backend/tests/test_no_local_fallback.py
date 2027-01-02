"""run_executor=pod: no spec, coder, verify or review run starts a process on the
server. A run without a pod waits with the reason shown and keeps its work."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import MINIMAL_SPEC
from sqlmodel import Session, select
from test_land_conflict_round import LANDED, Env, git
from test_pod_executor import FakeKube
from test_pod_headless import LocalPodKube, needs_setsid
from test_review_session import (
    CLAUDE_MODEL,
    TOKEN,
    ScriptedKube,
    _git,
    _resolved,
    _result,
    _setup,
)

from app import headless, pods, post_merge, procs, runner, workspaces
from app.models import (
    PostMergeRun,
    Project,
    Story,
    StoryEvent,
    StoryNote,
    StoryStatus,
)
from app.providers import GatewayError
from app.providers import claude_code as cc
from app.registry import ProviderRegistry
from app.runner import CONFLICT_ROUND_DEADLINE_S, _HeadlessRequeued

REASON = "no API server"
WAIT = f"waiting for a worker pod: {REASON}"


@pytest.fixture(autouse=True)
def pod_env(monkeypatch, tmp_path):
    monkeypatch.setenv("POD_NAME", "fubala-0")
    monkeypatch.setenv("POD_UID", "uid-123")
    monkeypatch.setenv("NODE_NAME", "stor01")
    monkeypatch.setenv("FUBALA_WORKER_IMAGE_REPO", "registry.example.com/fubala/fubala-worker")
    monkeypatch.setattr(pods, "preflight", lambda image: None)
    monkeypatch.setattr(pods, "CLAUDE_DIR", str(tmp_path / "pod" / ".claude"))
    pods._WARNED.clear()
    pods._FALLBACK_HELD.clear()
    yield
    pods._FALLBACK_HELD.clear()
    pods._LIVE.clear()
    pods.set_kube_factory(None)


@pytest.fixture
def local(monkeypatch) -> list[str]:
    """Spies on the three ways a run starts a process on the server."""
    calls: list[str] = []

    def stage(*a, **k):
        calls.append("run_code_stage")
        raise AssertionError("local coder")

    async def cli(*a, **k):
        calls.append("_run_cli")
        raise AssertionError("local claude")

    def run(*a, **k):
        calls.append("LocalExecutor.run")
        raise AssertionError("local process")

    monkeypatch.setattr(headless, "run_code_stage", stage)
    monkeypatch.setattr(cc, "_run_cli", cli)
    monkeypatch.setattr(procs.LocalExecutor, "run", run)
    return calls


def _break_builder(monkeypatch):
    def build(*a, **k):
        raise pods.PodUnavailable(REASON)

    monkeypatch.setattr(pods, "build_executor", build)


def _claude(monkeypatch, r):
    resolved = _resolved(r)
    monkeypatch.setattr(type(r), "_claude_code_target", lambda self, model: (resolved, TOKEN))


def _pod_story(tmp_path, monkeypatch, kube, **settings):
    """A coded story in ai_review, pod mode, on a claude model."""
    r, wt = _setup(
        tmp_path, monkeypatch, run_executor="pod", worker_image="t1",
        write_tools_enabled=True, **settings,
    )
    monkeypatch.setattr(pods, "_kube_factory", lambda: kube)
    _claude(monkeypatch, r)
    with Session(r.engine) as db:
        story = db.get(Story, "s1")
        story.model = CLAUDE_MODEL
        story.verify_result = json.dumps({"passed": True, "command": "true", "attempts": 1})
        db.add(story)
        db.commit()
    return r, wt


def _row(r, sid="s1") -> Story:
    with Session(r.engine) as db:
        story = db.get(Story, sid)
        db.expunge(story)
        return story


def _shown(r, sid="s1") -> str:
    with Session(r.engine) as db:
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == sid)).all()
        return "\n".join(n.body for n in notes)


def _events(r, sid="s1") -> list[dict]:
    with Session(r.engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == sid)).all()
        return [json.loads(e.data) for e in rows]


def _set(r, sid="s1", **fields):
    with Session(r.engine) as db:
        story = db.get(Story, sid)
        for key, value in fields.items():
            setattr(story, key, value)
        db.add(story)
        db.commit()


def _idle(r):
    assert r._model_pool.holders() == []
    assert r._test_pool.holders() == []


def _launch(r, coder: bool, sid="s1"):
    async def go():
        with Session(r.engine) as db:
            r._launch(runner.story_payload(db.get(Story, sid)), coder)
        await asyncio.wait_for(r._tasks[sid], 60)

    asyncio.run(go())


# ---- waiting: every kind of run ------------------------------------------------


def test_coder_run_waits(tmp_path, monkeypatch, local):
    r, _ = _pod_story(tmp_path, monkeypatch, FakeKube())
    _set(r, status=StoryStatus.EXECUTING, base_ref=None)
    _break_builder(monkeypatch)

    _launch(r, True)

    assert local == []
    assert _row(r).status == StoryStatus.QUEUED, _row(r).error
    assert WAIT in _shown(r)
    _idle(r)


def test_spec_run_waits(tmp_path, monkeypatch, local):
    r, _ = _pod_story(tmp_path, monkeypatch, FakeKube())
    _set(r, status=StoryStatus.IN_PROGRESS, base_ref=None, spec=None)
    _break_builder(monkeypatch)

    _launch(r, False)

    assert local == []
    assert _row(r).status == StoryStatus.QUEUED
    assert WAIT in _shown(r)
    _idle(r)


def test_verify_waits(tmp_path, monkeypatch, local):
    r, wt = _pod_story(tmp_path, monkeypatch, FakeKube())
    _set(r, status=StoryStatus.EXECUTING)
    with Session(r.engine) as db:
        project = db.get(Project, "p1")
        project.verify_command = "true"
        db.add(project)
        db.commit()
        root = project.root
    _break_builder(monkeypatch)

    async def go():
        assert r._make_executor("s1", asyncio.get_running_loop()) is None

        async def coder_round(prompt):
            raise AssertionError("no fix round")

        with pytest.raises(_HeadlessRequeued):
            await r._verify_and_fix("s1", root, wt, coder_round, "t", MINIMAL_SPEC)

    asyncio.run(go())

    assert local == []
    assert _row(r).status == StoryStatus.QUEUED
    assert WAIT in _shown(r)
    _idle(r)


def test_ai_review_waits_and_keeps_the_spec(tmp_path, monkeypatch, local):
    r, _ = _pod_story(tmp_path, monkeypatch, FakeKube())
    _set(r, base_ref=None, spec_version=3)
    _break_builder(monkeypatch)

    _launch(r, False)

    story = _row(r)
    assert local == []
    assert (story.status, story.spec, story.spec_version) == (
        StoryStatus.AI_REVIEW,
        MINIMAL_SPEC,
        3,
    )
    assert WAIT in _shown(r)
    assert not [e for e in _events(r) if e.get("phase") == "ai_review"]
    _idle(r)


@pytest.mark.parametrize("broken", ["builder", "create", "exec"])
def test_code_review_waits_then_finishes_after_a_restart(tmp_path, monkeypatch, local, broken):
    """Also a pod that becomes unavailable later, with a fallback cap of 2."""
    kube = ScriptedKube([], node="dev1")
    if broken == "create":
        kube.create_error = RuntimeError(REASON)
    if broken == "exec":
        kube.exec_error = RuntimeError(REASON)
    r, wt = _pod_story(tmp_path, monkeypatch, kube, worker_fallback_parallel=2)
    real_build = pods.build_executor
    if broken == "builder":
        _break_builder(monkeypatch)
    head, verify = git(wt, "rev-parse", "HEAD"), _row(r).verify_result

    for _ in range(3):  # three waits in a row count nothing
        _launch(r, True)

    story = _row(r)
    assert local == []
    assert story.status == StoryStatus.AI_REVIEW, (story.error, story.ai_review, _events(r))
    assert (git(wt, "rev-parse", "HEAD"), story.verify_result) == (head, verify)
    assert "waiting for a worker pod: " in _shown(r) and REASON in _shown(r)
    assert _shown(r).count("waiting for a worker pod: ") == 1
    assert story.spec_rejects in (0, None) and r._attempts.get("s1", 0) == 0
    assert not [e for e in _events(r) if e.get("review_pod_requeue") or e.get("pod_lost_requeue")]
    assert not [e for e in _events(r) if "from" in e]  # no status change
    _idle(r)

    # a new process: the tick picks the orphan up and the review runs in the pod
    monkeypatch.setattr(pods, "build_executor", real_build)
    kube.create_error = kube.exec_error = None
    kube.sessions = [(0, _result("VERDICT: REJECTED - no"))] * 3
    restarted = runner.StoryRunner(r.engine, r.gateway, registry=r.registry)

    async def go():
        await restarted._tick(1)
        await asyncio.wait_for(restarted._tasks["s1"], 60)

    asyncio.run(go())

    assert local == []
    assert "session" in kube.log
    assert _row(r).status != StoryStatus.AI_REVIEW
    assert not [e for e in _events(r) if e.get("phase") in ("coder", "spec")]


def test_a_lost_pod_keeps_the_review_stage(tmp_path, monkeypatch, local):
    r, _ = _pod_story(tmp_path, monkeypatch, FakeKube())

    async def go():
        ex = r._make_executor("s1", asyncio.get_running_loop())
        r._executors["s1"] = ex
        r._running.add("s1")
        assert r._requeue_pod_lost("s1", "gone", ex) is True
        assert r._requeue_pod_lost("s1", "gone", ex) is False  # the cap of one

    asyncio.run(go())

    assert _row(r).status == StoryStatus.AI_REVIEW
    (event,) = [e for e in _events(r) if e.get("pod_lost_requeue")]
    assert event["from"] == event["to"] == StoryStatus.AI_REVIEW


def test_review_reuses_the_specs_pod_when_the_quota_is_full(tmp_path, monkeypatch, local):
    spec = MINIMAL_SPEC
    kube = ScriptedKube([(0, _result(spec)), (0, _result("VERDICT: APPROVED"))], node="dev1")
    r, _ = _pod_story(tmp_path, monkeypatch, kube)
    _set(r, status=StoryStatus.IN_PROGRESS, base_ref=None, spec=None)
    real_create = kube.create_pod

    def create(body):
        if kube.created:
            raise RuntimeError("exceeded quota")
        real_create(body)

    kube.create_pod = create

    _launch(r, False)

    assert local == []
    assert len(kube.created) == 1
    assert kube.log == ["session", "session"]
    assert _row(r).status == StoryStatus.HUMAN_REVIEW


def test_a_timed_out_ai_review_is_not_approved(tmp_path, monkeypatch, local):
    r, _ = _pod_story(tmp_path, monkeypatch, ScriptedKube([(124, "")], node="dev1"))
    _set(r, base_ref=None)

    async def go():
        r._running.add("s1")
        with pytest.raises(GatewayError, match="timed out"):
            await r._run_ai_review("s1")

    asyncio.run(go())

    assert local == []
    assert _row(r).status == StoryStatus.AI_REVIEW
    assert _row(r).ai_verdict is None


def test_post_merge_without_a_pod_leaves_no_row(tmp_path, monkeypatch, local):
    r, wt = _pod_story(tmp_path, monkeypatch, FakeKube())
    with Session(r.engine) as db:
        project = db.get(Project, "p1")
        project.post_merge_command = "true"
        db.add(project)
        db.commit()
        head = git(Path(project.root), "rev-parse", "HEAD").strip()
    monkeypatch.setattr(post_merge, "is_active", lambda project: True)
    _break_builder(monkeypatch)

    asyncio.run(r._post_merge_run("p1", head=head))

    assert local == []
    with Session(r.engine) as db:
        assert db.exec(select(PostMergeRun)).all() == []
    assert r._postmerge_retry_at["p1"] > time.monotonic()


@pytest.mark.parametrize(("mode", "count"), [("in_process", 1), ("pod", 0)])
def test_start_warns_about_in_process_only(tmp_path, monkeypatch, caplog, mode, count):
    r, _ = _setup(tmp_path, monkeypatch, run_executor=mode)
    caplog.set_level(logging.WARNING, logger=runner.log.name)

    async def go():
        await r.start()
        r._task.cancel()

    asyncio.run(go())

    warned = [m for m in caplog.messages if "with the server user's rights" in m]
    assert len(warned) == count


# ---- conflict rounds ------------------------------------------------------------


def _conflict_env(tmp_path, monkeypatch, kube, **project_fields) -> Env:
    env = Env(tmp_path, **project_fields)
    from app.settings_store import save_settings

    save_settings(env.engine, {"run_executor": "pod", "worker_image": "t1"})
    monkeypatch.setattr(pods, "_kube_factory", lambda: kube)
    return env


def _round(env):
    asyncio.run(env.runner._run_conflict_round(env.sid))


def _age_round(env, seconds: float):
    with Session(env.engine) as db:
        for row in db.exec(select(StoryEvent).where(StoryEvent.story_id == env.sid)).all():
            row.created_at = row.created_at - timedelta(seconds=seconds)
            db.add(row)
        db.commit()


@pytest.mark.parametrize("path", ["a.txt", "b.txt"], ids=["coder", "verify-and-review"])
def test_conflict_round_waits(tmp_path, monkeypatch, local, land_calls, path):
    env = _conflict_env(tmp_path, monkeypatch, FakeKube())
    _claude(monkeypatch, env.runner)
    _break_builder(monkeypatch)
    env.main_commit(path, "uno\ntwo\nthree\n")  # b.txt merges cleanly
    assert env.conflict(["a.txt"])

    for _ in range(3):
        _round(env)

    assert local == [] and land_calls == []
    assert env.story().status == StoryStatus.LANDING
    assert [n["reason"] for n in env.notes() if n.get("conflict_round_pod_wait")] == [WAIT]
    assert env.round_notes() == []
    _idle(env.runner)


def test_conflict_review_resumes_without_a_second_verify(
    tmp_path, monkeypatch, local, land_calls
):
    kube = ScriptedKube([], node="dev1")
    env = _conflict_env(tmp_path, monkeypatch, kube)
    _claude(monkeypatch, env.runner)
    env.main_commit("b.txt", "b changed on main\n")
    assert env.conflict(["a.txt"])

    class Lost(list):
        def pop(self, index=0):
            raise RuntimeError("pod gone")  # the review session dies mid-run

    kube.sessions = Lost()
    _round(env)
    assert env.story().status == StoryStatus.LANDING
    assert kube.log == ["tests", "session"]

    _age_round(env, CONFLICT_ROUND_DEADLINE_S * 3)

    async def pickup():
        env.runner._conflict_retry_at.clear()
        kube.sessions = [(0, _result("VERDICT: APPROVED"))]
        await env.runner._pickup_conflict_rounds()
        await env.runner._conflict_tasks[env.sid]

    asyncio.run(pickup())

    assert local == []
    assert kube.log == ["tests", "session", "session"]  # one verify only
    assert len(land_calls) == 1


def test_a_second_lost_pod_parks_the_conflict_round(tmp_path, monkeypatch, local, land_calls):
    kube = ScriptedKube([], node="dev1")
    env = _conflict_env(tmp_path, monkeypatch, kube)
    _claude(monkeypatch, env.runner)
    env.main_commit("b.txt", "b changed on main\n")
    assert env.conflict(["a.txt"])

    class Lost(list):
        def pop(self, index=0):
            raise RuntimeError("pod gone")

    kube.sessions = Lost()
    _round(env)
    assert env.story().status == StoryStatus.LANDING
    _round(env)

    assert local == [] and land_calls == []
    assert env.story().status == StoryStatus.HUMAN_REVIEW
    assert "worker pod lost mid-run" in env.story().error


@needs_setsid
@pytest.mark.parametrize("resolving", [False, True], ids=["unknown-model", "resolved-model"])
def test_conflict_with_regenerated_and_coder_paths_succeeds_in_the_pod(
    tmp_path, monkeypatch, land_calls, resolving
):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text(
        "#!/bin/sh\n"
        "echo resolved > a.txt && git add a.txt\n"
        """echo '{"type":"result","subtype":"success","is_error":false,"""
        """"result":"VERDICT: APPROVED","num_turns":1,"usage":{}}'\n"""
    )
    (bindir / "claude").chmod(0o755)
    kube = LocalPodKube(tmp_path / "pod", bindir)
    rules = [{"glob": "b.txt", "command": "echo regenerated > b.txt"}]
    env = _conflict_env(tmp_path, monkeypatch, kube, regenerate_on_conflict=json.dumps(rules))
    (env.wt / "b.txt").write_text("story b\n")
    workspaces.commit(str(env.repo), env.sid, f"story {env.sid}: coder output")
    _set(env.runner, env.sid, approved_sha=git(env.wt, "rev-parse", "HEAD").strip())
    (env.repo / "a.txt").write_text("uno\ntwo\nthree\n")
    env.main_commit("b.txt", "main b\n")
    assert env.conflict(["a.txt", "b.txt"])
    if resolving:
        env.runner.registry = ProviderRegistry(env.engine)
        env.runner.registry.seed_if_empty()
        _claude(monkeypatch, env.runner)
        _set(env.runner, env.sid, model=CLAUDE_MODEL)

    def no_local(*a, **k):
        raise AssertionError("local coder")

    monkeypatch.setattr(headless, "run_code_stage", no_local)

    _round(env)

    (note,) = env.round_notes()
    assert note["outcome"] == "re-landing", note["park_reason"]
    assert note["mode"] == "regenerate+coder"
    assert (env.wt / "b.txt").read_text() == "regenerated\n"
    assert (env.wt / "a.txt").read_text() == "resolved\n"
    assert len(land_calls) == 1
    _git(env.wt, "merge-base", "--is-ancestor", "main", "HEAD")


def test_a_changing_error_text_is_noted_once(tmp_path, monkeypatch, local):
    """Real API errors carry new request ids and dates on every attempt."""
    kube = ScriptedKube([], node="dev1")
    r, _ = _pod_story(tmp_path, monkeypatch, kube)

    for n in range(3):
        kube.create_error = RuntimeError(f"(500) audit-id {n}")
        _launch(r, True)

    assert local == []
    assert _shown(r).count("waiting for a worker pod: ") == 1


def test_a_conflict_round_reads_the_target_after_the_pod_wait(
    tmp_path, monkeypatch, local, land_calls
):
    """The target moves while the round waits: base, ids and merge stay one tip."""
    kube = ScriptedKube([(0, _result("VERDICT: APPROVED"))], node="dev1")
    env = _conflict_env(tmp_path, monkeypatch, kube)
    _claude(monkeypatch, env.runner)
    env.main_commit("b.txt", "b changed on main\n")
    assert env.conflict(["a.txt"])
    second = "0123456789abcdef0123456789abcdef"
    real_prepare = pods.PodExecutor.prepare
    real_sync = runner.StoryRunner._sync_push_root
    moved: list[str] = []
    prepared: list[bool] = []
    synced_after_prepare: list[bool] = []

    def prepare(ex):
        if not moved:
            (env.repo / "c.txt").write_text("c changed during the wait\n")
            git(env.repo, "commit", "-qam", f"story {second}: coder output")
            moved.append(git(env.repo, "rev-parse", "HEAD").strip())
            real_prepare(ex)
            prepared.append(True)
        else:
            real_prepare(ex)

    def sync(self, *args):
        synced_after_prepare.append(bool(prepared))
        real_sync(self, *args)

    monkeypatch.setattr(pods.PodExecutor, "prepare", prepare)
    monkeypatch.setattr(runner.StoryRunner, "_sync_push_root", sync)

    _round(env)

    merged = git(env.wt, "rev-parse", "HEAD^2").strip()
    assert [merged] == moved
    (take_in,) = [e for e in _events(env.runner, env.sid) if "base_ref_to" in e]
    assert (env.story().base_ref, take_in["base_ref_to"]) == (merged, merged)
    (note,) = env.round_notes()
    assert note["outcome"] == "re-landing", note["park_reason"]
    assert set(note["landed_ids"]) == {LANDED, second}
    assert synced_after_prepare[0] is True
    assert local == [] and len(land_calls) == 1


@pytest.mark.parametrize("pod", ["first", "replacement"])
def test_a_conflict_round_pod_wait_runs_against_no_deadline(
    tmp_path, monkeypatch, local, land_calls, pod
):
    """While the pod is being prepared the watchdog neither parks nor cancels."""
    kube = ScriptedKube([(0, _result("VERDICT: APPROVED"))], node="dev1")
    env = _conflict_env(tmp_path, monkeypatch, kube)
    _claude(monkeypatch, env.runner)
    env.main_commit("b.txt", "b changed on main\n")
    assert env.conflict(["a.txt"])
    real_prepare = pods.PodExecutor.prepare
    real_drop = pods.PodExecutor.drop_if_ended
    drops: list[int] = []
    seen: list[StoryStatus] = []

    def slow_prepare(ex):
        # the replacement: the pod ends before the review (the second check)
        if ex.pod_name is None and not seen and (pod == "first" or len(drops) == 2):
            _age_round(env, CONFLICT_ROUND_DEADLINE_S * 3)
            env.runner._conflict_retry_at[env.sid] = float("inf")  # no second round
            asyncio.run(env.runner._pickup_conflict_rounds())
            seen.append(env.story().status)
        real_prepare(ex)

    def drop(ex, needed_s=None):
        drops.append(1)
        if pod == "replacement" and len(drops) == 2:
            ex._delete_pod(reason="ended_in_wait")
            return True
        return real_drop(ex, needed_s)

    monkeypatch.setattr(pods.PodExecutor, "prepare", slow_prepare)
    monkeypatch.setattr(pods.PodExecutor, "drop_if_ended", drop)

    _round(env)

    assert seen == [StoryStatus.LANDING]
    assert len(land_calls) == 1
