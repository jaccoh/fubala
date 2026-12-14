"""The code review answers an eight-item checklist under fixed headings.

An approval whose review lacks one of the `CHECKLIST_ITEMS` headings is
`incomplete`, naming the missing item; a rejection stands.
"""

from __future__ import annotations

from test_review_session import (
    MUTATION,
    ReviewGW,
    _block,
    _incomplete,
    _ledger,
    _run,
    _setup,
    _state,
)

from app import review_evidence
from app.models import StoryGate, StoryStatus
from app.review_evidence import CHECKLIST_ITEMS, checklist_missing


def _review(*, drop: str | None = None) -> str:
    return "Looked at the diff.\n\n" + "".join(
        f"### {item}\nnone\n\n" for item in CHECKLIST_ITEMS if item != drop
    )


def _gw(verdict: str) -> ReviewGW:
    """A reviewer whose only checklist headings are the ones in `verdict`."""
    return ReviewGW(review_a="Read it.\n\n" + _block(MUTATION), verdict=verdict, checklist="")


def test_checklist_items_in_order():
    assert CHECKLIST_ITEMS == (
        "Correctness and edge cases",
        "Error handling",
        "Security",
        "Concurrency and idempotence",
        "Test quality",
        "Naming and duplication",
        "Docs drift",
        "Scope",
    )


def test_checklist_missing():
    assert checklist_missing(_review()) == []
    assert checklist_missing(_review(drop="Security")) == ["Security"]
    assert checklist_missing("") == list(CHECKLIST_ITEMS)
    # missing items come back in checklist order
    assert checklist_missing("### Scope\n### Security\n") == [
        item for item in CHECKLIST_ITEMS if item not in ("Security", "Scope")
    ]


def test_checklist_heading_match_is_strict():
    assert checklist_missing(_review(drop="Scope") + "## Scope pass\n") == ["Scope"]
    assert checklist_missing(_review(drop="Security") + "**Security**\nnone\n") == ["Security"]
    assert checklist_missing(_review(drop="Security") + "see ### Security\n") == ["Security"]
    assert checklist_missing(_review(drop="Security") + "####### Security\n") == ["Security"]
    # 1-6 `#`, optional whitespace, any case, an optional colon
    for heading in ("# security", "######Security:", "##  SECURITY :  "):
        assert checklist_missing(_review(drop="Security") + heading + "\nnone\n") == []


def test_decide_checklist():
    flags = review_evidence.SessionFlags()
    decide = review_evidence.decide
    assert decide("approved", _ledger(), flags) == ("approved", None)
    assert decide("approved", _ledger(checklist_missing=["Security"]), flags) == (
        "incomplete", "checklist omits: Security",
    )
    assert decide("approved", _ledger(checklist_missing=["Security", "Scope"]), flags) == (
        "incomplete", "checklist omits: Security, Scope",
    )
    # a rejection is never downgraded
    assert decide("rejected", _ledger(checklist_missing=["Security"]), flags) == ("rejected", None)
    # every earlier cause keeps its precedence
    assert decide(
        "approved", _ledger(checklist_missing=["Security"], files_unopened=["a.py"]), flags
    ) == ("incomplete", "FILES OPENED omits: a.py")


def test_complete_review_is_approved(tmp_path, monkeypatch):
    gw = _gw(_review() + "VERDICT: APPROVED")
    r, _wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    _run(r)
    status, verdict, review, _e, _n = _state(r)
    assert (status, verdict) == (StoryStatus.HUMAN_REVIEW, "approved"), review


def test_review_missing_a_heading_is_incomplete(tmp_path, monkeypatch):
    gw = _gw(_review(drop="Security") + "VERDICT: APPROVED")
    r, _wt = _setup(tmp_path, monkeypatch, gw=gw)
    _run(r)
    _incomplete(r, "checklist omits: Security")
    assert "Result: **incomplete** (checklist omits: Security)" in _state(r)[2]


def test_rejection_without_the_checklist_stays_rejected(tmp_path, monkeypatch):
    gw = _gw("VERDICT: CHANGES REQUESTED - wrong sign")
    r, _wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    _run(r)
    assert _state(r)[1] == "rejected"
