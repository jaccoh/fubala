"""The AI code review judges each human reject reason against the WHOLE
diff, never against a slice of it.

Incident (merge train 50a9f97c): a rework whose fix lived in an earlier
chunk was marked "not in this chunk" -> NOT ADDRESSED. The reviewer always
gets the whole diff: one prompt up to the size threshold, one prompt per file
(each with the reasons and the full list of changed files) plus a summary
above it. The reasons are answered in the verdict turn, against all files,
and a point that only frames the others answers 'framing - see reasons n-m'
with no file:line required.

Code rounds run through the fake claude CLI in script mode via
headless_helpers (spec -> approve -> coder -> human gate -> reject -> rerun
-> code review); the spec and review phases stay on the app gateway. The
per-file shape follows test_reviewer_diff_cap.py.
"""

import json

from fastapi.testclient import TestClient
from headless_helpers import (
    ReasonedRetryGW,
    _takein_story_to_review_gate,
    cli_prompts,
    use_script_fake,
    wait_for_status,
)
from test_execution import (
    init_repo,
)

from app.main import create_app
from app.runner import StoryRunner

# written into big.py, whose diff alone exceeds the patched 2000-char
# threshold, so the review goes one file per prompt
BIG_MARKER = "BIG_FILE_MARKER_5DF7"
CANCEL_MARKER = "CANCELLED = True"
REASON = "add the cancel flag to cancel.py"
REASON_HEAD = "add the cancel flag to cancel.py"


class _ChunkedReasonGW(ReasonedRetryGW):
    """Marker-routed gateway for a rework diff past the per-file threshold.

    Round 1's coder writes big.py (~2.4k chars); the post-reject rerun adds
    cancel.py, the change the human asked for. With the threshold patched to
    2000 chars, big.py and cancel.py each get their own review prompt.

    `judgement_replies` is consumed in order by the reviews that carry the
    reasons section.
    """

    def __init__(self, judgement_replies: list[str]):
        super().__init__()
        self.judgement_replies = list(judgement_replies)
        self.judgements = 0

    def script_env(self) -> dict[str, str]:
        return {
            **super().script_env(),
            "FAKE_CLAUDE_WRITE_PATH": "big.py",
            # round 1: only the big file -> the first review is already
            # per file, and nothing addresses the human's reason yet
            "FAKE_CLAUDE_WRITE_CONTENT": (
                f"# big file\nMARKER = '{BIG_MARKER}'\n" + "VALUE = 1\n" * 320
            ),
            # the rerun adds the change the human asked for; git orders
            # big.py before cancel.py, so cancel.py is file 2/2
            "FAKE_CLAUDE_REWRITE_PATH": "cancel.py",
            "FAKE_CLAUDE_REWRITE_CONTENT": f"{CANCEL_MARKER}  # the cancel flag\n",
        }

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        from app.providers import Delta as D
        from app.providers import Usage as U

        prompt = (messages[-1].get("content") or "")
        if prompt.startswith("=== CODE REVIEW REQUEST"):
            self.calls += 1
            self.prompts.append(prompt)
            if "## Human reject reasons to verify" in prompt:
                self.judgements += 1
                reply = self.judgement_replies.pop(0) if self.judgement_replies else (
                    "Reason 1: ADDRESSED — cancel.py:1"
                )
                yield D(text=f"{reply}\n\nVERDICT: APPROVED")
            else:
                yield D(text="Reviewed: clean.\n\nVERDICT: APPROVED")
            yield U(prompt_tokens=1, completion_tokens=1)
            return
        async for event in super().stream_chat(
            model=model,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
        ):
            yield event


def _reason_notes(client, sid):
    """note-kind events written by the code reviewer, parsed."""
    detail = client.get(f"/api/v1/stories/{sid}").json()
    return [
        json.loads(e["data"])
        for e in detail.get("events") or []
        if e["kind"] == "note" and json.loads(e["data"]).get("by") == "code-reviewer"
    ]


def test_reason_fixed_in_another_file_is_still_judged_against_the_whole_diff(
    tmp_path, monkeypatch, legacy_review
):
    """AC: the fix lives in the second file of a diff over the threshold.
    Every per-file prompt carries the reasons section and the list of all
    changed files, each file's diff is in its own prompt, and the verdict
    turn (reasons, no diff) answers once: the reviewer's ADDRESSED answer is
    accepted and the story reaches the human gate approved."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "rwd1.db"))
    monkeypatch.setattr("app.runner.DIFF_CHUNK_SIZE", 2000)
    turns: list[str] = []
    review_turn = StoryRunner._review_turn

    async def spy(self, story_id, messages, **kw):
        turns.append(messages[-1]["content"])
        return await review_turn(self, story_id, messages, **kw)

    monkeypatch.setattr(StoryRunner, "_review_turn", spy)

    gw = _ChunkedReasonGW(["Reason 1: ADDRESSED — cancel.py:1"])
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "whole diff reason", verify_command=""
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        pre_prompts, pre_turns = len(gw.prompts), len(turns)
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": REASON})

        final = wait_for_status(client, sid, ("human_review", "failed", "done"))
        assert final["status"] == "human_review", final.get("error")
        assert final["ai_verdict"] == "approved", final.get("error")
        assert not _reason_notes(client, sid), _reason_notes(client, sid)

        after = gw.prompts[pre_prompts:]
        review_prompts = [p for p in after if p.startswith("=== CODE REVIEW REQUEST")]
        assert len(review_prompts) == 1, [p[:80] for p in after]
        prompt = review_prompts[0]
        assert "## Human reject reasons to verify" in prompt
        assert REASON_HEAD in prompt
        assert "Points to check, one by one:" in prompt
        # the verdict turn's request: reasons and changed files, no diff
        assert BIG_MARKER not in prompt and CANCEL_MARKER not in prompt
        assert "- big.py" in prompt and "- cancel.py" in prompt

        # each file's whole diff went to its own prompt, reasons included
        per_file = [
            p for p in turns[pre_turns:] if p.startswith("=== CODE REVIEW REQUEST (file ")
        ]
        assert [p.splitlines()[0] for p in per_file] == [
            "=== CODE REVIEW REQUEST (file 1/2: big.py) ===",
            "=== CODE REVIEW REQUEST (file 2/2: cancel.py) ===",
        ]
        assert BIG_MARKER in per_file[0] and CANCEL_MARKER not in per_file[0]
        assert CANCEL_MARKER in per_file[1] and BIG_MARKER not in per_file[1]
        for p in per_file:
            assert "## Human reject reasons to verify" in p
            assert "- big.py" in p and "- cancel.py" in p
        assert not any("not shown" in p for p in turns)
        assert sum(
            p.startswith("=== CODE REVIEW SUMMARY ===") for p in turns[pre_turns:]
        ) == 1

        assert gw.judgements == 1
        assert "Reason 1: ADDRESSED — cancel.py:1" in (final["ai_review"] or "")
        assert "VERDICT: APPROVED" in (final["ai_review"] or "")


def test_reason_absent_from_the_diff_is_not_addressed(tmp_path, monkeypatch, legacy_review):
    """AC: nothing carries the change — the reviewer says NOT
    ADDRESSED, the override rejects the approving verdict, the story is
    requeued and the note names the reason."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "rwd2.db"))
    monkeypatch.setattr("app.runner.DIFF_CHUNK_SIZE", 2000)

    gw = _ChunkedReasonGW(
        [
            "Reason 1: NOT ADDRESSED — no part of the diff adds the cancel "
            "flag to cancel.py",
            "Reason 1: ADDRESSED — cancel.py:1",
        ]
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "absent reason", verify_command=""
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        pre_events = len(client.get(f"/api/v1/stories/{sid}").json()["events"])
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": REASON})

        final = wait_for_status(client, sid, ("human_review", "failed", "done"))
        assert final["status"] == "human_review", final.get("error")

        detail = client.get(f"/api/v1/stories/{sid}").json()
        after = detail["events"][pre_events:]
        ai_verdicts = [
            json.loads(e["data"])["verdict"]
            for e in after
            if e["kind"] == "ai_review"
        ]
        assert "rejected" in ai_verdicts, ai_verdicts
        requeued = [
            json.loads(e["data"])
            for e in after
            if e["kind"] == "status" and json.loads(e["data"]).get("to") == "queued"
        ]
        assert any(r.get("from") == "ai_review" for r in requeued), requeued

        naming = [
            n
            for n in _reason_notes(client, sid)
            if (n.get("reason") or "").startswith("Reason 1 NOT ADDRESSED")
        ]
        assert naming, _reason_notes(client, sid)
        assert "cancel" in naming[0]["reason"], naming[0]
        assert REASON_HEAD in naming[0]["reason"], naming[0]


# ---- framing --------------------------------------------------------------


class _FramingGW(ReasonedRetryGW):
    """Answers a two-point rejection whose first point only frames the
    second."""

    def __init__(self, reply: str):
        super().__init__()
        self.reply = reply
        self.reasoned_reviews = 0

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
        from app.providers import Delta as D
        from app.providers import Usage as U

        prompt = (messages[-1].get("content") or "")
        if prompt.startswith("=== CODE REVIEW REQUEST"):
            self.calls += 1
            self.prompts.append(prompt)
            if "## Human reject reasons to verify" in prompt:
                self.reasoned_reviews += 1
                yield D(text=self.reply)
            else:
                yield D(text="VERDICT: APPROVED")
            yield U(prompt_tokens=1, completion_tokens=1)
            return
        async for event in super().stream_chat(
            model=model,
            messages=messages,
            tools=tools,
            max_output_tokens=max_output_tokens,
        ):
            yield event


FRAMING_REASON = (
    "1. the retry contract: this point only frames the next one "
    "2. set X = 1 in feature.py"
)


def test_framing_answer_needs_no_evidence():
    """AC (unit): an answer starting with 'framing' passes the override
    without file:line evidence — a framing point has no change of its own
    to cite — while a non-framing unevidenced answer still rejects."""
    from app.runner import _unaddressed_reason

    points = ["the retry contract framing", "set X = 1 in feature.py"]
    assert (
        _unaddressed_reason(
            "Reason 1: framing — see reasons 2\n"
            "Reason 2: ADDRESSED — feature.py:1",
            points,
        )
        is None
    )
    # case-insensitive, and framing prose may carry doubt-adjacent words
    assert (
        _unaddressed_reason(
            "Reason 1: Framing — assumed scope, see reason 2\n"
            "Reason 2: ADDRESSED — feature.py:1",
            points,
        )
        is None
    )
    # a non-framing answer still needs evidence
    rejection = _unaddressed_reason(
        "Reason 1: ADDRESSED — covered by the framing above\n"
        "Reason 2: ADDRESSED — feature.py:1",
        points,
    )
    assert rejection is not None and "Reason 1" in rejection, rejection


def test_framing_point_reaches_the_human_gate(tmp_path, monkeypatch, legacy_review):
    """AC (pipeline): a reviewer who answers the framing point with
    'framing — see reason 2' and the real point with file:line evidence is
    not rejected for the missing citation on the framing point."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "rwd3.db"))

    gw = _FramingGW(
        "Reason 1: framing — see reason 2\n"
        "Reason 2: ADDRESSED — feature.py:1\n\n"
        "VERDICT: APPROVED"
    )
    log = use_script_fake(tmp_path, monkeypatch, gw)
    with TestClient(create_app(gateway=gw)) as client:
        sid = _takein_story_to_review_gate(
            client, repo, "framing point", verify_command=""
        )
        assert cli_prompts(log, "code"), "no code round reached the fake CLI"
        pre_events = len(client.get(f"/api/v1/stories/{sid}").json()["events"])
        client.post(f"/api/v1/stories/{sid}/reject", json={"reason": FRAMING_REASON})

        final = wait_for_status(client, sid, ("human_review", "failed", "done"))
        assert final["status"] == "human_review", final.get("error")
        assert final["ai_verdict"] == "approved", final.get("error")

        detail = client.get(f"/api/v1/stories/{sid}").json()
        after = detail["events"][pre_events:]
        assert [
            json.loads(e["data"])["verdict"]
            for e in after
            if e["kind"] == "ai_review"
        ] == ["approved"]
        assert not [
            n
            for n in _reason_notes(client, sid)
            if (n.get("reason") or "").startswith("Reason")
        ], _reason_notes(client, sid)
