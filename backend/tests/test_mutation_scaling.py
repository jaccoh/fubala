"""Generated mutations: a count scaled to the changed source lines, aimed at
changed guards, refusals, comparisons and booleans (`review_methods.mutation`)."""

from __future__ import annotations

import pytest
from test_move_check import _agent, make_project, read_methods
from test_review_session import MUTATION, ReviewGW, _block, _run, _setup, _state

from app import review_evidence, review_methods
from app.models import StoryGate

CFG = review_methods.DEFAULTS["mutation"]
PAY = (
    "def charge(amount, limit, user):\n"
    "    if amount <= 0:\n"
    '        raise ValueError("amount")\n'
    "    if user is None or not user.active:\n"
    "        return None\n"
    "    total = amount if amount < limit else limit\n"
    "    ok = user.vip and user.paid\n"
    "    flag = not ok\n"
    "    return total, flag\n"
)


def diff_of(path: str, text: str, changed: set[int] | None = None) -> str:
    """A one-hunk diff of `path`: the `changed` lines added (default: all),
    the others context."""
    lines = text.splitlines()
    body = [
        ("+" if changed is None or n in changed else " ") + line
        for n, line in enumerate(lines, 1)
    ]
    old = len(lines) - sum(1 for b in body if b.startswith("+"))
    return "\n".join(
        [
            f"diff --git a/{path} b/{path}",
            f"--- a/{path}",
            f"+++ b/{path}",
            f"@@ -1,{old} +1,{len(lines)} @@",
            *body,
        ]
    ) + "\n"


def source(n: int) -> str:
    return "".join(f"x{i} = {i}\n" for i in range(n))


# ---- count ----------------------------------------------------------------------


@pytest.mark.parametrize(("n", "expected"), [(3, 2), (100, 4), (101, 5), (1000, 10)])
def test_count_scales_with_the_changed_source_lines(n, expected):
    lines = review_evidence.changed_source_lines(diff_of("app/big.py", source(n)))
    assert len(lines) == n
    assert review_evidence.mutation_count(len(lines), CFG) == expected


def test_count_follows_the_thresholds_and_a_truncated_diff_gets_max():
    cfg = {"enabled": True, "min": 1, "max": 6, "lines_per_mutation": 10}
    count = review_evidence.mutation_count
    assert [count(n, cfg) for n in (0, 10, 11, 45, 500)] == [1, 1, 2, 5, 6]
    assert count(3, cfg, truncated=True) == 6


def test_changed_source_lines_skips_tests_blanks_and_comments():
    diff = (
        diff_of("app/a.py", "x = 1\n\n# note\n    # indented note\ny = 2\n", {1, 2, 3, 4})
        + diff_of("web/a.ts", "// note\nconst a = 1\n")
        + diff_of("tests/conftest.py", "x = 1\n")
        + diff_of("app/test_a.py", "x = 1\n")
    )
    assert review_evidence.changed_source_lines(diff) == [("app/a.py", 1), ("web/a.ts", 2)]


# ---- generation -----------------------------------------------------------------


def test_changed_comparison_and_guard_each_get_a_valid_entry(tmp_path):
    (tmp_path / "pay.py").write_text(PAY)
    entries = review_evidence.generate_mutations(diff_of("pay.py", PAY, {2, 6}), tmp_path, 10)
    assert entries == [
        {
            "path": "pay.py", "line": 2, "original": "    if amount <= 0:",
            "replacement": "    if not (amount <= 0):", "tests": [],
        },
        {
            "path": "pay.py", "line": 6,
            "original": "    total = amount if amount < limit else limit",
            "replacement": "    total = amount if amount >= limit else limit", "tests": [],
        },
    ]
    for entry in entries:
        mutation, data, why = review_evidence.validate_mutation(entry, tmp_path, ())
        assert why is None and mutation is not None
        assert data == PAY.replace(entry["original"], entry["replacement"]).encode()


def test_order_is_guards_and_refusals_then_comparisons_then_booleans(tmp_path):
    (tmp_path / "pay.py").write_text(PAY)
    entries = review_evidence.generate_mutations(diff_of("pay.py", PAY), tmp_path, 10)
    # one entry per line; the closing `return` is not a refusal
    assert [(e["line"], e["replacement"].strip()) for e in entries] == [
        (2, "if not (amount <= 0):"),
        (3, "pass"),
        (4, "if not (user is None or not user.active):"),
        (5, "pass"),
        (6, "total = amount if amount >= limit else limit"),
        (7, "ok = user.vip or user.paid"),
        (8, "flag = ok"),
    ]
    assert review_evidence.generate_mutations(diff_of("pay.py", PAY), tmp_path, 3) == entries[:3]


@pytest.mark.parametrize(
    ("line", "mutated"),
    [
        ("x = a == b", "x = a != b"),
        ("x = a != b", "x = a == b"),
        ("x = a >= b", "x = a < b"),
        ("x = a > b", "x = a <= b"),
        ("x = (a) in (b)", "x = (a) not in (b)"),
        ("x = a not in b", "x = a in b"),
        ("x = a is b", "x = a is not b"),
        ("x = a is not b", "x = a is b"),
        ("x = a or b", "x = a and b"),
        ("x = not (a)", "x = (a)"),
    ],
)
def test_operator_swaps(tmp_path, line, mutated):
    (tmp_path / "m.py").write_text(line + "\n")
    entries = review_evidence.generate_mutations(diff_of("m.py", line + "\n"), tmp_path, 5)
    assert [e["replacement"] for e in entries] == [mutated]


def test_round_robin_over_files_and_python_only(tmp_path):
    guards = (
        "def f(a, b):\n    if a:\n        return 1\n    if b:\n        return 2\n    return 3\n"
    )
    for name in ("a.py", "b.py"):
        (tmp_path / name).write_text(guards)
    (tmp_path / "c.ts").write_text("if (a == b) { throw x }\n")
    diff = (
        diff_of("a.py", guards, {2, 4})
        + diff_of("b.py", guards, {2, 4})
        + diff_of("c.ts", "if (a == b) { throw x }\n")
        + diff_of("gone.py", guards)
    )
    entries = review_evidence.generate_mutations(diff, tmp_path, 3)
    assert [(e["path"], e["line"]) for e in entries] == [("a.py", 2), ("b.py", 2), ("a.py", 4)]


# ---- validate_mutation: test-support files --------------------------------------


def test_conftest_is_a_valid_target_and_a_test_file_is_refused(tmp_path):
    (tmp_path / "tests").mkdir()
    for name in ("conftest.py", "helpers.py", "test_x.py"):
        (tmp_path / "tests" / name).write_text("LIMIT = 1\n")
    entry = {"line": 1, "original": "LIMIT = 1", "replacement": "LIMIT = 2"}
    for name in ("conftest.py", "helpers.py"):
        mutation, data, why = review_evidence.validate_mutation(
            {**entry, "path": f"tests/{name}"}, tmp_path, ()
        )
        assert why is None and mutation is not None and data == b"LIMIT = 2\n"
    mutation, data, why = review_evidence.validate_mutation(
        {**entry, "path": "tests/test_x.py"}, tmp_path, ()
    )
    assert mutation is None and data is None and why == "test files cannot be mutated"


# ---- decide and render ----------------------------------------------------------


def _mutation_run(status: str, generated: bool) -> review_evidence.MutationRun:
    mutation = review_evidence.Mutation("calc.py", 2, "a", "b", generated=generated)
    return review_evidence.MutationRun(
        mutation, status, 124 if status == "timeout" else 1, generated=generated
    )


def _ledger(*runs, **kw) -> review_evidence.Ledger:
    return review_evidence.Ledger(
        test_run=review_evidence.TestRun("t", 0, ["tests/test_calc.py"]),
        mutations=list(runs), mutations_block=True, generated_target=2,
        files_unopened=[], **kw,
    )


def test_generated_runs_without_a_result_are_incomplete():
    flags = review_evidence.SessionFlags()
    cause = "mutation method produced no killed or survived result"
    picked = _mutation_run("killed", False)
    timed_out = _ledger(picked, _mutation_run("timeout", True))
    assert review_evidence.decide("approved", timed_out, flags) == ("incomplete", cause)
    skipped = _ledger(picked, skipped=[(_mutation_run("killed", True).mutation, "no tests")])
    assert review_evidence.decide("approved", skipped, flags) == ("incomplete", cause)
    killed = _ledger(picked, _mutation_run("timeout", True), _mutation_run("killed", True))
    assert review_evidence.decide("approved", killed, flags) == ("approved", None)
    # a generated result never stands in for the reviewer's own entries
    only_generated = _ledger(_mutation_run("killed", True))
    assert review_evidence.decide("approved", only_generated, flags) == (
        "incomplete", "every mutation entry was refused",
    )  # fmt: skip
    # nothing generated (method off, or nothing to mutate): the existing rule
    off = _ledger(picked)
    off.generated_target = 0
    assert review_evidence.decide("approved", off, flags) == ("approved", None)


def test_render_counts_and_tags_the_generated_runs():
    ledger = _ledger(
        _mutation_run("killed", False), _mutation_run("survived", True),
        generated_count=1, changed_source_lines=30,
    )
    section = review_evidence.render_section(ledger)
    assert "- Generated mutations: 1/2 (30 changed lines)" in section
    assert "- Mutation 1: **killed** (rc 1) `calc.py:2` `a` -> `b`\n" in section
    assert "- Mutation 2: **survived** (rc 1) `calc.py:2` `a` -> `b` (generated)\n" in section
    ledger.generated_target = 0
    assert "Generated mutations" not in review_evidence.render_section(ledger)


# ---- code review ----------------------------------------------------------------


def _review(tmp_path, monkeypatch, *picked: dict, generated: bool = True):
    """The review of test_review_session's diff (calc.py, check.py and a test)
    with generated mutations on (unless `generated` is false: the project
    default); returns (verdict, review text, ledger)."""
    r, _ = _setup(
        tmp_path, monkeypatch, gw=ReviewGW(review_a="ok\n\n" + _block(*picked)),
        gate=StoryGate.HUMAN, generated=generated,
    )
    ledgers: list[review_evidence.Ledger] = []
    decide = review_evidence.decide

    def spy(verdict, ledger, flags, reason=None):
        ledgers.append(ledger)
        return decide(verdict, ledger, flags, reason)

    monkeypatch.setattr(review_evidence, "decide", spy)
    _run(r)
    _status, verdict, review, _err, _notes = _state(r)
    return verdict, review, ledgers[-1]


def test_hand_picked_entry_runs_alongside_the_generated_ones(tmp_path, monkeypatch):
    verdict, review, ledger = _review(tmp_path, monkeypatch, MUTATION)
    assert verdict == "approved"
    runs = [(m.mutation.path, m.mutation.line, m.generated, m.status) for m in ledger.mutations]
    # check.py line 2 holds the diff's only comparison (`in`)
    assert runs == [("calc.py", 2, False, "killed"), ("check.py", 2, True, "killed")]
    assert ledger.mutations[1].mutation.replacement.count(" not in ") == 1
    assert ledger.mutations[1].command.endswith("check.py tests/test_calc.py")
    # 4 changed source lines ask for `min` (2); the diff has one candidate
    assert (ledger.generated_count, ledger.generated_target) == (1, 2)
    assert "- Generated mutations: 1/2 (4 changed lines)" in review
    assert "- Mutation 1: **killed**" in review and "- Mutation 2: **killed**" in review
    assert "(generated)" not in review.split("- Mutation 2:")[0]
    assert review.split("- Mutation 2:")[1].splitlines()[0].endswith("(generated)")


def test_default_adds_no_generated_mutations(tmp_path, monkeypatch):
    assert CFG["enabled"] is False
    verdict, review, ledger = _review(tmp_path, monkeypatch, MUTATION, generated=False)
    assert verdict == "approved"
    runs = [(m.mutation.path, m.mutation.line, m.generated, m.status) for m in ledger.mutations]
    assert runs == [("calc.py", 2, False, "killed")]
    assert ledger.generated_target == 0 and "Generated mutations" not in review


def test_line_covered_by_a_hand_picked_entry_gets_no_generated_one(tmp_path, monkeypatch):
    picked = {
        "path": "check.py", "line": 2, "tests": ["tests/test_calc.py"],
        "original": "sys.exit(0 if 'return a + b' in open('calc.py').read() else 1)",
        "replacement": "sys.exit(1 if 'return a + b' in open('calc.py').read() else 0)",
    }
    verdict, review, ledger = _review(tmp_path, monkeypatch, picked)
    assert verdict == "approved"
    assert [m.generated for m in ledger.mutations] == [False]
    assert ledger.generated_target == 0 and "Generated mutations" not in review


# ---- review_methods.mutation setting --------------------------------------------


@pytest.mark.parametrize(
    "values",
    [
        {"min": 0},
        {"max": "10"},
        {"lines_per_mutation": True},
        {"min": 5, "max": 4},
        {"rate": 3},
    ],
)
def test_invalid_mutation_thresholds_get_422(client, tmp_path, values):
    url = make_project(client, tmp_path)
    assert client.patch(url, json={"review_methods": {"mutation": values}}).status_code == 422
    assert read_methods(client, url) == review_methods.DEFAULTS


def test_agent_may_only_tighten_the_mutation_thresholds(client, tmp_path, monkeypatch):
    url = make_project(client, tmp_path)

    def patch(values):
        return client.patch(url, json={"review_methods": {"mutation": values}})

    assert patch({"enabled": True}).status_code == 200  # off by default; a human turns it on
    _agent(monkeypatch)

    lowered = patch({"max": 9})
    assert lowered.status_code == 403
    assert lowered.json()["detail"].startswith("human-only action loosen review_methods")
    for loosening in ({"min": 1}, {"lines_per_mutation": 26}, {"enabled": False}):
        assert patch(loosening).status_code == 403
    assert patch({"min": 3, "max": 12, "lines_per_mutation": 20}).status_code == 200
    assert read_methods(client, url)["mutation"] == {
        "enabled": True, "min": 3, "max": 12, "lines_per_mutation": 20,
    }  # fmt: skip
