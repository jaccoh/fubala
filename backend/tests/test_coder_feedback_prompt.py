"""A coder rework run must see why its previous attempt was rejected.

Found 23 Oct 2026 on ems stories c6548d63 and 6c937c2e: three rework rounds
in a row ignored every rejection, because the prompt builder read the newest
note event AFTER recording the run's own worktree note in the same session --
so the newest note was always {"worktree": ...} and the reason never reached
the coder. These tests capture the coder's prompt on the rework round.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    _takein_story_to_review_gate,
    _takein_wait_status,
    cli_prompts,
    use_script_fake,
)
from test_execution import init_repo
from test_run_verify_tool import ScriptedGW

from app.main import create_app

AI_REASON = "point 1 unaddressed: the stop still cancels one quarter"
HUMAN_REASON = "1. cancel the whole segment 2. keep it across a restart"
REWRITE_CONTENT = "X = 2  # reworked\n"


class _ReviewGW(TakeInGW):
    """App gateway for spec and AI review; each code review takes the next
    verdict from `verdicts`, then answers APPROVED. Code rounds run through
    the fake claude CLI."""

    def __init__(self, verdicts: list[str], **kwargs):
        super().__init__(**kwargs)
        self.verdicts = list(verdicts)

    async def stream_chat(self, *, model, messages, tools=None, **kwargs):
        from app.providers import Delta as D
        from app.providers import Usage as U

        prompt = messages[-1].get("content") or ""
        if prompt.startswith("=== CODE REVIEW REQUEST"):
            self.prompts.append(prompt)
            self.calls += 1
            yield D(text=self.verdicts.pop(0) if self.verdicts else "VERDICT: APPROVED")
            yield U(prompt_tokens=1, completion_tokens=1)
            return
        async for event in super().stream_chat(
            model=model, messages=messages, tools=tools, **kwargs
        ):
            yield event


class RecordingGW(ScriptedGW):
    """ScriptedGW that keeps every call's messages, so a test can read the
    exact prompt each pipeline stage sent.

    The `coder_calls` branch exists only for the two unported importers
    (test_spec_gate_feedback_notes, test_coder_operator_notes_prompt), which
    still run pump code rounds through the gateway. A coder call is spotted by
    its `write_file` tool offer (only reject-retry rounds are filtered out). Remove it when those
    files are ported."""

    def __init__(self, moves):
        super().__init__(moves)
        self.messages: list[list[dict]] = []
        self.coder_calls: list[str] = []

    async def stream_chat(self, *, model, messages, tools=None, **kwargs):
        self.messages.append(messages)
        if any((t.get("function") or {}).get("name") == "write_file"
               for t in tools or []):
            for m in messages:
                content = m.get("content") if isinstance(m, dict) else None
                if m.get("role") == "user" and isinstance(content, str):
                    # reject-retry rounds also offer write_file; they are
                    # not the CODE round whose prompt these tests read
                    if not content.startswith("=== CODE REJECT"):
                        self.coder_calls.append(content)
                    break
        async for event in super().stream_chat(model=model, messages=messages,
                                               tools=tools, **kwargs):
            yield event


def _coder_prompts(source: RecordingGW | Path) -> list[str]:
    """The user prompt of every coder RUN, in call order. A Path is the fake
    CLI's prompt log. A RecordingGW run makes several gateway calls (tool
    round, closing round) over the same conversation, so consecutive calls
    carrying the same prompt are one run."""
    if isinstance(source, Path):
        return cli_prompts(source, "code")
    out: list[str] = []
    for content in source.coder_calls:
        if not out or out[-1] != content:
            out.append(content)
    return out


def _wait_human_review(client, sid, name, timeout=40.0):  # noqa: ANN001
    cur = _takein_wait_status(client, sid, ("human_review", "failed"), timeout)
    assert cur["status"] == "human_review", f"{name}: {cur.get('error')}"
    return cur


def test_the_rework_prompt_carries_the_code_reviewers_rejection(
    tmp_path, monkeypatch, legacy_review
):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cfp1.db"))
    gw = _ReviewGW([f"VERDICT: REJECTED - {AI_REASON}"],
                   rewrite_content=REWRITE_CONTENT)
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        _takein_story_to_review_gate(client, repo, "rework ai", verify_command="")
        prompts = _coder_prompts(log)
        assert len(prompts) >= 2, prompts
        assert AI_REASON in prompts[-1], prompts[-1]
        assert "Previous attempt feedback" in prompts[-1]


def test_the_rework_prompt_carries_the_humans_code_gate_reasons(
    tmp_path, monkeypatch, legacy_review
):
    """After a human rejects at the code gate, the next coder round sees the
    human's reason verbatim -- also when the AI review rejected again in
    between (its one-line reason must not hide the human's numbered list)."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cfp2.db"))
    gw = _ReviewGW(["VERDICT: APPROVED", f"VERDICT: REJECTED - {AI_REASON}"],
                   rewrite_content=REWRITE_CONTENT)
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "rework human", verify_command=""
        )
        r = client.post(f"/api/v1/stories/{sid}/reject",
                        json={"reason": HUMAN_REASON, "by": "coordinator"})
        assert r.status_code == 200, r.text
        _wait_human_review(
            client, sid, "test_the_rework_prompt_carries_the_humans_code_gate_reasons"
        )
        prompts = _coder_prompts(log)
        assert len(prompts) >= 3, [p[:80] for p in prompts]
        # the round right after the human reject
        assert HUMAN_REASON in prompts[1], prompts[1]
        # the round after the AI review rejected again: both reasons
        assert HUMAN_REASON in prompts[2], prompts[2]
        assert AI_REASON in prompts[2], prompts[2]


def test_a_worktree_note_is_never_read_as_feedback(
    tmp_path, monkeypatch, legacy_review
):
    """The first coder round has no rejection behind it: no feedback block,
    and the run's own worktree note never shows up as one."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cfp3.db"))
    gw = _ReviewGW([])
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        _takein_story_to_review_gate(client, repo, "first round", verify_command="")
        prompts = _coder_prompts(log)
        assert prompts, "no code round reached the fake CLI"
        assert "Previous attempt feedback" not in prompts[0]
        assert "worktree" not in json.dumps(prompts[0]).lower() or \
            ".fubala-worktrees" not in prompts[0]


def test_proc_cleanup_notes_are_never_human_reject_reasons(tmp_path):
    """`proc_cleanup` diagnostics carry a `reason` ("cancel"/"timeout") but a
    `kind` key; they must not reach any prompt as a human reject reason."""
    from sqlmodel import Session
    from test_proc_groups import _make_runner

    from app.models import Project, Story, StoryStatus
    from app.runner import (
        _code_gate_reasons,
        _coder_feedback,
        record_event,
    )

    r = _make_runner(tmp_path)
    with Session(r.engine) as db:
        db.add(Project(id="p1", name="demo", root=str(tmp_path)))
        db.add(Story(id="s1", title="t", status=StoryStatus.AI_REVIEW, project_id="p1"))
        record_event(db, "s1", "spec_approved", {})
        for reason in ("cancel", "timeout", "timeout", "timeout"):
            record_event(
                db, "s1", "note",
                {"kind": "proc_cleanup", "reason": reason, "command": "pytest",
                 "pid": 1, "age_s": 5},
            )
        db.commit()
        assert _code_gate_reasons(db, "s1") == []
        assert _coder_feedback(db, "s1") is None
        assert [f for f in r._reject_feedback(db, "s1") if f.source == "operator"] == []
        record_event(db, "s1", "note", {"reason": "X", "by": "coordinator"})
        db.commit()
        assert _code_gate_reasons(db, "s1") == ["X"]
        assert [f.reason for f in r._reject_feedback(db, "s1")] == ["X"]
