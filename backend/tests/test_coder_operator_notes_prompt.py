"""The coder prompt carries the operator's notes written since the newest
spec approval -- verbatim, author- and time-labelled.

Story 856ff62a, 24 Oct 2026: steering a running story required a reject,
which resets the pipeline; the coder prompt now renders POST /notes written
after the newest `spec_approved` as primary steering (same selection query
the code-review prompt uses, `_operator_notes_since`). These tests run the
code rounds through the fake claude CLI and read the coder prompt from its
prompt log, so what a coder round actually saw is asserted, not what a
helper returned.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
from headless_helpers import (
    TakeInGW,
    _takein_story_to_review_gate,
    _takein_wait_status,
    use_script_fake,
)
from test_coder_feedback_prompt import _coder_prompts
from test_execution import init_repo

from app.main import create_app
from app.runner import (
    _CODER_NOTES_CAP,
    AGENT_AUTHORS,
    _coder_operator_notes_section,
)

SECTION = "## Operator notes since the spec approval (follow them)"
NOTE_BODY = "also export CANCELLED from the package __init__"


def _post_note(client, sid: str, body: str, author: str) -> dict:
    r = client.post(
        f"/api/v1/stories/{sid}/notes", json={"body": body, "author": author}
    )
    assert r.status_code == 201, r.text
    return r.json()


def test_note_after_spec_approval_reaches_the_coder_prompt(
    tmp_path, monkeypatch, legacy_review
):
    """A note posted through POST /notes after the spec was approved appears
    verbatim in the next coder prompt, author- and time-labelled, as primary
    steering: after the spec, before the rework feedback."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "con0.db"))
    gw = TakeInGW(rewrite_content="A = 2\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "note after approval", verify_command=""
        )
        posted = _post_note(client, sid, NOTE_BODY, "op")
        r = client.post(
            f"/api/v1/stories/{sid}/reject",
            json={"reason": "apply the note", "by": "coordinator"},
        )
        assert r.status_code == 200, r.text
        final = _takein_wait_status(
            client, sid, ("human_review", "failed"), timeout=40.0
        )
        assert final["status"] == "human_review", final.get("error")

        prompts = _coder_prompts(log)
        assert prompts, "no coder prompt captured"
        prompt = prompts[-1]
        assert SECTION in prompt, prompt
        expected = f"- [{posted['created_at']}] (from op): {NOTE_BODY}"
        assert expected in prompt, prompt
        # primary steering: after the spec, before the rework feedback
        assert prompt.index("## Spec to implement") < prompt.index(SECTION)
        assert prompt.index(SECTION) < prompt.index("## Previous attempt feedback")


def test_note_from_before_the_approval_stays_out(tmp_path, monkeypatch, legacy_review):
    """A note written BEFORE the spec was approved predates the story's
    execution start: it never qualifies as post-approval steering, even on
    the retry round."""
    from datetime import timedelta

    from app.config import get_settings
    from app.db import make_engine, session_scope
    from app.models import StoryNote, utcnow

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "con1.db"))
    gw = TakeInGW(rewrite_content="A = 2\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "test_note_from_before_the_approval_stays_out", verify_command=""
        )
        engine = make_engine(get_settings())
        with session_scope(engine) as db:
            db.add(
                StoryNote(
                    story_id=sid,
                    body="pre-approval context that must not steer the coder",
                    author="op",
                    # written an hour before the approval happened
                    created_at=utcnow() - timedelta(hours=1),
                )
            )
        r = client.post(
            f"/api/v1/stories/{sid}/reject",
            json={"reason": "apply the note", "by": "coordinator"},
        )
        assert r.status_code == 200, r.text
        final = _takein_wait_status(
            client, sid, ("human_review", "failed"), timeout=40.0
        )
        assert final["status"] == "human_review", final.get("error")

        prompts = _coder_prompts(log)
        assert prompts
        assert SECTION not in prompts[-1], prompts[-1]
        assert "pre-approval context" not in prompts[-1], prompts[-1]


def test_pipeline_authored_note_stays_out(tmp_path, monkeypatch, legacy_review):
    """The pipeline's own diagnostics (AGENT_AUTHORS and fubala) never steer
    the coder: only operator-authored notes qualify."""
    from app.config import get_settings
    from app.db import make_engine, session_scope
    from app.models import StoryNote

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "con2.db"))
    gw = TakeInGW(rewrite_content="A = 2\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "test_pipeline_authored_note_stays_out", verify_command=""
        )
        engine = make_engine(get_settings())
        with session_scope(engine) as db:
            for author in (*AGENT_AUTHORS, "fubala"):
                db.add(
                    StoryNote(
                        story_id=sid,
                        body=f"diagnostic written by {author}",
                        author=author,
                    )
                )
        r = client.post(
            f"/api/v1/stories/{sid}/reject",
            json={"reason": "apply the note", "by": "coordinator"},
        )
        assert r.status_code == 200, r.text
        final = _takein_wait_status(
            client, sid, ("human_review", "failed"), timeout=40.0
        )
        assert final["status"] == "human_review", final.get("error")

        prompts = _coder_prompts(log)
        assert prompts
        assert SECTION not in prompts[-1], prompts[-1]
        assert "diagnostic written by" not in prompts[-1], prompts[-1]


def test_no_qualifying_notes_renders_no_section(tmp_path, monkeypatch, legacy_review):
    """No operator notes at all: the section is absent entirely -- no empty
    header for the coder to trip over."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "con3.db"))
    gw = TakeInGW(rewrite_content="A = 2\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "test_no_qualifying_notes_renders_no_section", verify_command=""
        )
        r = client.post(
            f"/api/v1/stories/{sid}/reject",
            json={"reason": "apply the note", "by": "coordinator"},
        )
        assert r.status_code == 200, r.text
        final = _takein_wait_status(
            client, sid, ("human_review", "failed"), timeout=40.0
        )
        assert final["status"] == "human_review", final.get("error")

        prompts = _coder_prompts(log)
        assert prompts
        assert SECTION not in prompts[-1], prompts[-1]


def test_cap_keeps_newest_notes_and_marks_the_cut():
    """Over the 8000-char cap the NEWEST notes survive, the oldest are cut,
    and a one-line omission marker sits at the top of the section; the
    rendered section never exceeds the cap."""
    iso = "2026-10-24T10:00:00+00:00"
    body = "x" * 90  # entry ~ 140 chars with label -> ~55 notes per cap
    notes = [(iso, f"op{i}", f"note {i}: {body}") for i in range(120)]
    oldest_body, newest_body = notes[0][2], notes[-1][2]

    section = _coder_operator_notes_section(notes)

    assert len(section) <= _CODER_NOTES_CAP
    assert "(older notes omitted)" in section
    assert newest_body in section
    assert oldest_body not in section
    # entries render oldest first among those kept -> the newest one last
    entries = [ln for ln in section.splitlines() if ln.startswith("- [")]
    assert entries, section
    assert entries[-1].endswith(newest_body)


def test_cap_marker_only_when_something_was_dropped():
    """Under the cap nothing is omitted: no marker line, oldest first."""
    iso = "2026-10-24T10:00:00+00:00"
    notes = [(iso, "op", f"note {i}") for i in range(3)]

    section = _coder_operator_notes_section(notes)

    assert "(older notes omitted)" not in section
    entries = [ln for ln in section.splitlines() if ln.startswith("- [")]
    assert [e.split(": ", 1)[1] for e in entries] == [
        "note 0",
        "note 1",
        "note 2",
    ]


def test_second_spec_approval_shifts_the_cutoff(tmp_path, monkeypatch, legacy_review):
    """The cut-off is the NEWEST spec_approved marker: notes written before a
    re-approval (e.g. a spec retry round) do not steer the coder, notes
    after it do. A second approval cannot come through POST /approve for a
    code-gate story (that route merges), so the marker is recorded the way
    the respec flow does. The stale note postdates the FIRST approval, so the
    test only passes when the cutoff moves to the second one."""
    from datetime import UTC, timedelta

    from sqlmodel import select

    from app.config import get_settings
    from app.db import make_engine, session_scope
    from app.models import StoryEvent, StoryNote, utcnow
    from app.runner import record_event

    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "con4.db"))
    gw = TakeInGW(rewrite_content="A = 2\n")
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "test_second_spec_approval_shifts_the_cutoff", verify_command=""
        )
        engine = make_engine(get_settings())
        with session_scope(engine) as db:
            t1 = db.exec(
                select(StoryEvent.created_at)
                .where(StoryEvent.story_id == sid, StoryEvent.kind == "spec_approved")
                .order_by(StoryEvent.id.asc())
            ).first()
            assert t1 is not None
            if t1.tzinfo is None:
                t1 = t1.replace(tzinfo=UTC)
            now = utcnow()
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            # between the first approval and the second (whose utcnow() is >= now)
            stale_at = t1 + (now - t1) / 2
            assert t1 < stale_at < now
            db.add(
                StoryNote(
                    story_id=sid,
                    body="stale steering from before the re-approval",
                    author="op",
                    created_at=stale_at,
                )
            )
            record_event(db, sid, "spec_approved", {"by": "t"})
            db.add(
                StoryNote(
                    story_id=sid,
                    body="fresh steering written after the re-approval",
                    author="op",
                    created_at=now + timedelta(minutes=5),
                )
            )
        r = client.post(
            f"/api/v1/stories/{sid}/reject",
            json={"reason": "apply the note", "by": "coordinator"},
        )
        assert r.status_code == 200, r.text
        final = _takein_wait_status(
            client, sid, ("human_review", "failed"), timeout=40.0
        )
        assert final["status"] == "human_review", final.get("error")

        prompts = _coder_prompts(log)
        assert prompts
        prompt = prompts[-1]
        assert SECTION in prompt, prompt
        assert "fresh steering written after the re-approval" in prompt, prompt
        assert "stale steering from before the re-approval" not in prompt, prompt
