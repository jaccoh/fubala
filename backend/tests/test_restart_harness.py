"""Restart harness: kill the runner at five points in a story and compare the
outcome with an uninterrupted run of the same script.

SCOPE. This is an in-process harness on one SQLite database. It does not
reproduce a kubelet SIGKILL, the PVC or worker pods, and it claims nothing
about them.

CRASH FIDELITY. The "crash" restart cancels the runner's tasks and awaits
them, without `stop()`, drain or `procs.kill_all()`. Awaiting the cancelled
tasks lets their `except`/`finally` blocks run, which a real crash would not
allow; the crash here is therefore gentler than a real one. A crash also
leaves the old verify process group alive: the test closes the held FIFO
writer after the restart so that orphan exits.

Code rounds run through the fake claude CLI (`execution="headless"`, `script`
mode). The code round is held by a parked fake CLI and detected by polling its
marker file (off the event loop, in a thread); an orphaned parked CLI is killed
after a crash restart. Gateway waits are event-based, and the verify command is
`cat <fifo>`, which blocks until the test closes a writer. The only `sleep` is
the 0.2 s gap between the two crashes of the chaos case.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
from collections import defaultdict

import pytest
from conftest import MINIMAL_SPEC
from headless_helpers import (
    cli_calls,
    install_fake_claude,
    wait_for_park,
    wait_pid_gone,
)
from sqlmodel import Session, select
from test_execution import phase_of
from test_restart_recovery import (
    make_worktree,
    resumed_events,
    resumed_notes,
    second_runner,
    seed_stage,
)
from test_slots import WAIT, add_story, coder_settings, drain, make_runner

from app import procs
from app.models import Story, StoryEvent, StoryStatus
from app.providers import Delta, Usage
from app.settings_store import load_settings

SPEC = "=== SPEC REQUEST ==="
AI_REVIEW = "=== AI REVIEW REQUEST ==="
CODER = "=== CODE REQUEST ==="
FIX = "=== FIX REQUEST ==="
CODE_REVIEW = "=== CODE REVIEW REQUEST ==="
VERIFY = "verify"
FIX_ROUNDS = 2


class BlockingGateway:
    """Scripted model that can hold one chosen call until released."""

    def __init__(self) -> None:
        self.calls: list[tuple[str | None, str]] = []
        self.entered: dict[tuple[str, int], asyncio.Event] = defaultdict(asyncio.Event)
        self.release = asyncio.Event()
        self.armed: tuple[str, int] | None = None
        self.per_phase: dict[str, int] = defaultdict(int)
        self.in_flight: dict[str, int] = defaultdict(int)
        self.max_in_flight: dict[str, int] = defaultdict(int)

    def arm(self, phase: str, nth: int = 1) -> asyncio.Event:
        self.armed = (phase, nth)
        return self.entered[(phase, nth)]

    def open_all(self) -> None:
        self.armed = None
        self.release.set()

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        phase = phase_of(messages)
        title = next(
            (
                line.removeprefix("# Story: ").strip()
                for m in messages
                if isinstance(m.get("content"), str)
                for line in m["content"].splitlines()
                if line.startswith("# Story: ")
            ),
            "",
        )
        self.calls.append((phase, title))
        self.per_phase[phase or ""] += 1
        key = (phase or "", self.per_phase[phase or ""])
        self.in_flight[title] += 1
        self.max_in_flight[title] = max(self.max_in_flight[title], self.in_flight[title])
        try:
            self.entered[key].set()
            if phase in (CODER, FIX):
                raise AssertionError("pump CODE/FIX reached the gateway")
            if self.armed == key:
                await self.release.wait()
            if phase == SPEC:
                yield Delta(text=MINIMAL_SPEC)
            elif phase in (AI_REVIEW, CODE_REVIEW):
                yield Delta(text="fine\n\nVERDICT: APPROVED")
            else:
                yield Delta(text="done")
            yield Usage(prompt_tokens=1, completion_tokens=1)
        finally:
            self.in_flight[title] -= 1


class FifoVerify:
    """`verify_command` is `cat <fifo>`. Opening the FIFO for writing returns
    exactly when verify starts; closing the writer releases it with exit 0."""

    def __init__(self, tmp_path) -> None:
        self.path = str(tmp_path / "verify.fifo")
        os.mkfifo(self.path)
        self.command = f"cat {self.path}"
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.hold = False
        self.stopping = False
        self.task: asyncio.Task | None = None

    def start(self, *, hold: bool) -> None:
        self.hold = hold
        self.task = asyncio.create_task(self._feed())

    async def _feed(self) -> None:
        first = True
        while not self.stopping:
            writer = await asyncio.to_thread(open, self.path, "w")
            try:
                if self.stopping:
                    return
                if first and self.hold:
                    self.entered.set()
                    await self.release.wait()
                first = False
            finally:
                writer.close()

    async def stop(self) -> None:
        self.stopping = True
        self.release.set()
        if self.task is None:
            return
        # a non-blocking reader lets a feeder thread blocked in open() return
        fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
        os.close(fd)
        await asyncio.wait_for(self.task, WAIT)


async def graceful(runner, monkeypatch):
    monkeypatch.setenv("FUBALA_DRAIN_SECONDS", "1")
    await runner.stop()


async def crash(runner, monkeypatch):
    tasks = [t for t in [runner._task, *runner._tasks.values()] if t is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def settle(runner) -> None:
    launched = 0
    orig = runner._launch

    def counting(*args, **kwargs):
        nonlocal launched
        launched += 1
        return orig(*args, **kwargs)

    runner._launch = counting
    try:
        for _ in range(10):
            launched = 0
            await runner._tick(1)
            await drain(runner)
            if launched == 0:
                return
    finally:
        runner._launch = orig
    pytest.fail("settle: ticks kept launching stories after 10 rounds")


def stage_start(runner, sid: str) -> int:
    """Id of the last status event that entered `executing` (0 if none)."""
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == "status")
        ).all()
    ids = [r.id for r in rows if json.loads(r.data).get("to") == StoryStatus.EXECUTING]
    return max(ids, default=0)


def verify_events(runner, sid: str) -> int:
    after = stage_start(runner, sid)
    with Session(runner.engine) as db:
        rows = db.exec(
            select(StoryEvent).where(StoryEvent.story_id == sid, StoryEvent.kind == "verify")
        ).all()
    return len([r for r in rows if r.id > after])


def outcome(runner, gateway, sid: str, log) -> dict:
    with Session(runner.engine) as db:
        story = db.get(Story, sid)
        status, spec_version, base_ref = story.status, story.spec_version, story.base_ref
    root = load_settings(runner.engine)["project_root"]
    # a story that ended at the spec gate has no branch yet
    diff = (
        subprocess.run(
            ["git", "diff", "--name-only", base_ref, f"fubala/{sid}"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        if base_ref
        else []
    )
    return {
        "status": status,
        "spec_version": spec_version,
        "files": sorted(diff),
        "calls": len(gateway.calls) + len(cli_calls(log)),
        "verifies": verify_events(runner, sid),
    }


class Rig:
    """One scenario: runner, gateway, FIFO verify, and the story."""

    def __init__(self, tmp_path, kill_point: str, monkeypatch) -> None:
        tmp_path.mkdir()
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.base_path = os.environ.get("PATH", "")
        self.log = tmp_path / "cli-prompts.jsonl"
        self.plain = install_fake_claude(tmp_path, "script", env=self._env())
        self.parked: list[int] = []
        self.parks = 0
        self.kill_point = kill_point
        self.gateway = BlockingGateway()
        self.fifo = FifoVerify(tmp_path)
        self.runners: list = []
        self.sid = ""

    def _env(self) -> dict[str, str]:
        return {
            "FAKE_CLAUDE_WRITE_PATH": "harness.txt",
            "FAKE_CLAUDE_WRITE_CONTENT": "harness\n",
            "FAKE_CLAUDE_PROMPT_LOG": str(self.log),
        }

    def use(self, bindir) -> None:
        self.monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{self.base_path}")

    def parking_fake(self):
        """A fake CLI that parks in its code round; returns (bindir, marker)."""
        self.parks += 1
        sub = self.tmp_path / f"park{self.parks}"
        sub.mkdir()
        marker = sub / "parked.pid"
        env = {**self._env(), "FAKE_CLAUDE_PARK_ON": "code", "FAKE_CLAUDE_PARK_MARKER": str(marker)}
        return install_fake_claude(sub, "script", env=env), marker

    def watch_park(self, marker) -> asyncio.Event:
        """Event set once the fake CLI behind `marker` has parked."""
        event = asyncio.Event()

        async def wait() -> None:
            self.parked.append(await asyncio.to_thread(wait_for_park, marker))
            event.set()

        self.watcher = asyncio.create_task(wait())
        return event

    def kill_parked(self) -> None:
        for pid in self.parked:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def build(self):
        self.use(self.plain)
        runner = make_runner(
            self.tmp_path,
            self.gateway,
            story_poll_interval=60,
            **coder_settings(
                self.tmp_path, verify_command=self.fifo.command, verify_fix_rounds=FIX_ROUNDS
            ),
        )
        self.runners.append(runner)
        if self.kill_point in (SPEC, AI_REVIEW):
            self.sid = add_story(runner, "harness", StoryStatus.QUEUED, execution="headless")
        else:
            self.sid = add_story(
                runner, "harness", StoryStatus.EXECUTING, spec=MINIMAL_SPEC, execution="headless"
            )
            make_worktree(runner, self.sid, commit=False)
            seed_stage(runner, self.sid, 0, 0)
        return runner

    async def restart(self, old, how, monkeypatch, bindir=None):
        await how(old, monkeypatch)
        self.use(bindir or self.plain)
        runner = second_runner(old, self.gateway)
        self.runners.append(runner)
        await runner.start()
        # a crash leaves the parked CLI alive and registered in procs
        self.kill_parked()
        for pid in self.parked:
            wait_pid_gone(pid)
        return runner

    async def finish(self) -> None:
        self.gateway.open_all()
        self.kill_parked()
        await self.fifo.stop()
        last = self.runners[-1]
        if last._task is not None or last._tasks:
            await last.stop()

    def hold_until_entered(self) -> asyncio.Event:
        """Hold the kill point; the returned event fires when it is reached."""
        if self.kill_point == VERIFY:
            self.fifo.start(hold=True)
            return self.fifo.entered
        self.fifo.start(hold=False)
        if self.kill_point == CODER:
            bindir, marker = self.parking_fake()
            self.use(bindir)
            return self.watch_park(marker)
        return self.gateway.arm(self.kill_point)


KILL_POINTS = [SPEC, CODER, VERIFY, AI_REVIEW, CODE_REVIEW]
KILL_IDS = ["spec", "code", "verify", "ai_review", "code_review"]


async def baseline(tmp_path, kill_point: str, monkeypatch) -> dict:
    rig = Rig(tmp_path / "baseline", kill_point, monkeypatch)
    runner = rig.build()
    rig.fifo.start(hold=False)
    try:
        await runner.start()
        await settle(runner)
        return outcome(runner, rig.gateway, rig.sid, rig.log)
    finally:
        await rig.finish()


@pytest.mark.parametrize("how", [graceful, crash], ids=["graceful", "crash"])
@pytest.mark.parametrize("kill_point", KILL_POINTS, ids=KILL_IDS)
def test_restart_matches_uninterrupted_baseline(tmp_path, monkeypatch, kill_point, how):
    async def scenario() -> None:
        base = await baseline(tmp_path, kill_point, monkeypatch)
        rig = Rig(tmp_path / "killed", kill_point, monkeypatch)
        runner = rig.build()
        try:
            entered = rig.hold_until_entered()
            # runner 1 is only ticked, never started: the story is its own,
            # not a restart orphan, so it leaves no resumed note
            await runner._tick(1)
            await asyncio.wait_for(entered.wait(), WAIT)
            runner = await rig.restart(runner, how, monkeypatch)
            rig.gateway.open_all()
            rig.fifo.release.set()
            await settle(runner)
            got = outcome(runner, rig.gateway, rig.sid, rig.log)
            assert got["status"] == base["status"]
            assert got["spec_version"] == base["spec_version"]
            assert got["files"] == base["files"]
            assert got["calls"] <= base["calls"] + 1
            assert got["verifies"] <= 1 + FIX_ROUNDS
            assert procs.registered_groups(rig.sid) == set()
        finally:
            await rig.finish()

    asyncio.run(scenario())


def test_two_rapid_crash_restarts_run_the_story_once(tmp_path, monkeypatch):
    async def scenario() -> None:
        base = await baseline(tmp_path, CODER, monkeypatch)
        rig = Rig(tmp_path / "chaos", CODER, monkeypatch)
        runner = rig.build()
        try:
            entered = rig.hold_until_entered()
            # runner 1 is only ticked, never started: the story is its own,
            # not a restart orphan, so it leaves no resumed note
            await runner._tick(1)
            await asyncio.wait_for(entered.wait(), WAIT)
            pid1 = rig.parked[0]
            # runner 2 must be mid-round at the second crash, not finished
            bindir2, marker2 = rig.parking_fake()
            runner = await rig.restart(runner, crash, monkeypatch, bindir2)
            await runner._tick(1)
            await asyncio.wait_for(rig.watch_park(marker2).wait(), WAIT)
            wait_pid_gone(pid1)  # one coder at a time
            await asyncio.sleep(0.2)  # the gap between the two crashes, not a wait
            runner = await rig.restart(runner, crash, monkeypatch)
            rig.gateway.open_all()
            await settle(runner)
            got = outcome(runner, rig.gateway, rig.sid, rig.log)
            assert got["status"] == base["status"]
            assert got["spec_version"] == base["spec_version"]
            assert got["files"] == base["files"]
            assert len(resumed_events(runner, rig.sid)) == 2
            assert len(resumed_notes(runner, rig.sid)) == 2
            assert rig.gateway.max_in_flight["harness"] <= 1
            assert procs.registered_groups(rig.sid) == set()
        finally:
            await rig.finish()

    asyncio.run(scenario())
