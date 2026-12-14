"""An approval without a changed-test run stands when the existing tests kill
every mutation or the diff is documentation only; every evidence block names
the basis of its verdict."""

from __future__ import annotations

from app import review_evidence
from app.review_evidence import Ledger, Mutation, MutationRun, SessionFlags, TestRun

FLAGS = SessionFlags()


def _mut(status: str, rc: int = 1) -> MutationRun:
    return MutationRun(Mutation("calc.py", 2, "a", "b"), status, rc)


def _ledger(**kw) -> Ledger:
    base = {
        "mutations_block": True, "files_unopened": [], "changed_paths": ["calc.py"],
    }  # fmt: skip
    return Ledger(**{**base, **kw})


def _section(ledger: Ledger, decision: str, cause: str | None) -> str:
    basis = review_evidence.verdict_basis(decision, cause, ledger)
    return review_evidence.render_section(
        ledger, cause if decision == "incomplete" else None, basis
    )


def test_no_changed_tests_and_every_mutation_killed_is_approved():
    ledger = _ledger(mutations=[_mut("killed"), _mut("killed")])
    decision, cause = review_evidence.decide("approved", ledger, FLAGS)
    assert (decision, cause) == ("approved", None)
    assert "2 of 2 mutations killed by existing tests" in _section(ledger, decision, cause)


def test_documentation_only_is_approved():
    ledger = _ledger(changed_paths=["README.md", "docs/x.md"], mutations_block=False)
    decision, cause = review_evidence.decide("approved", ledger, FLAGS)
    assert (decision, cause) == ("approved", None)
    assert "Basis: approved: documentation only" in _section(ledger, decision, cause)


def test_documentation_only_keeps_verdict_and_checklist():
    ledger = _ledger(changed_paths=["README.md"], mutations_block=False)
    assert review_evidence.decide(None, ledger, FLAGS) == (
        "incomplete", "the reviewer gave no verdict",
    )
    ledger.checklist_missing = ["x"]
    assert review_evidence.decide("approved", ledger, FLAGS) == (
        "incomplete", "checklist omits: x",
    )


def test_doc_class_is_narrow():
    assert review_evidence.is_doc_file("a/b/NOTES.md")
    assert review_evidence.is_doc_file("docs/runbook.txt")
    assert not review_evidence.is_doc_file("Dockerfile")
    assert not review_evidence.is_doc_file(".gitea/workflows/ci.yml")
    assert not _ledger(changed_paths=["README.md", "app/x.py"]).docs_only
    assert not _ledger(changed_paths=["docs/x.md"], changed_tests=["docs/test_x.md"]).docs_only
    assert not _ledger(changed_paths=[]).docs_only


def test_code_diff_without_a_mutation_run_is_incomplete():
    ledger = _ledger(mutations=[])
    assert review_evidence.decide("approved", ledger, FLAGS)[0] == "incomplete"
    timed_out = _ledger(mutations=[_mut("timeout", 124)])
    assert review_evidence.decide("approved", timed_out, FLAGS)[0] == "incomplete"


def test_changed_test_run_that_did_not_complete_is_incomplete():
    ledger = _ledger(
        test_run=TestRun("t", 124, ["tests/test_calc.py"]),
        changed_tests=["tests/test_calc.py"], mutations=[_mut("killed")],
    )
    assert review_evidence.decide("approved", ledger, FLAGS)[0] == "incomplete"
    ledger = _ledger(changed_tests=["tests/test_calc.py"], mutations=[_mut("killed")])
    assert review_evidence.decide("approved", ledger, FLAGS) == (
        "incomplete", "approved without a completed changed-test run",
    )


def test_a_surviving_mutation_keeps_the_downgrade():
    ledger = _ledger(mutations=[_mut("killed"), _mut("survived", 0)])
    decision, cause = review_evidence.decide("approved", ledger, FLAGS)
    assert (decision, cause) == ("incomplete", "approved without a completed changed-test run")
    assert f"Basis: incomplete: {cause}" in _section(ledger, decision, cause)


def test_basis_lines():
    passed = TestRun("t", 0, ["tests/test_calc.py"])
    ledger = _ledger(test_run=passed, mutations=[_mut("killed"), _mut("survived", 0)])
    assert review_evidence.verdict_basis("approved", None, ledger) == (
        "approved: changed tests passed; 1 of 2 mutations killed"
    )
    assert review_evidence.verdict_basis("rejected", None, ledger) == (
        "rejected: reviewer rejected"
    )


def test_render_section_without_basis_is_unchanged():
    ledger = _ledger(mutations=[_mut("killed")])
    plain = review_evidence.render_section(ledger)
    assert "Basis:" not in plain and plain.startswith("## Review evidence\n\n- Changed tests")
    with_basis = review_evidence.render_section(ledger, None, "approved: x")
    assert with_basis.replace("Basis: approved: x\n\n", "", 1) == plain
