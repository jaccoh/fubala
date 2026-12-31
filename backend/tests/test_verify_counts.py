import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlmodel import Session, SQLModel

from app import runner as runner_mod
from app.models import Story, StoryStatus
from app.verify_counts import (
    _summary_lines,
    count_mismatch,
    failed_tests,
    failed_tests_block,
    parse_summaries,
    trim_output,
)


def test_parse_ignores_log_text_and_reads_real_lines():
    assert parse_summaries("3 failed attempts in 2s of work\nretry 5 passed") is None
    out = "\x1b[31m=== 3 failed, 10 passed, 2 warnings in 1.5s (0:00:01) ===\x1b[0m\n"
    c = parse_summaries(out)
    assert c["lanes"] == [{"failed": 3, "passed": 10, "warnings": 2}]
    assert c["ran"] == 13
    assert parse_summaries("12 passed in 0.31s\n")["ran"] == 12


def test_three_lanes_survive_long_output():
    lanes = ["10 passed in 1.0s", "5 failed, 2 passed in 2.0s", "1 error in 0.5s"]
    filler = "x" * 8000 + "\n"
    out = "head\n" + filler + lanes[0] + "\n" + filler + lanes[1] + "\n" + filler
    out += lanes[2] + "\n" + filler + "tail\n"
    assert len(out) > 20_000
    trimmed = trim_output(out)
    for line in lanes:
        assert line in trimmed
    assert "chars omitted" in trimmed
    assert "tail" in trimmed and trimmed.startswith("head")
    counts = parse_summaries(out)
    assert len(counts["lanes"]) == 3
    assert counts["totals"]["failed"] == 5 and counts["totals"]["errors"] == 1


def test_all_middle_lines_and_short_output():
    assert trim_output("short") == "short"
    a, b, c = "1 passed in 1.0s", "2 passed in 1.0s", "3 passed in 1.0s"
    out = "h" * 1600 + "\n" + "\n".join(f"{x}\n{'y' * 3000}" for x in (a, b, c)) + "\n" + "t" * 3000
    t = trim_output(out)
    assert all(x in t for x in (a, b, c))


def test_count_mismatch():
    assert count_mismatch(0, parse_summaries("3 failed, 10 passed in 1.0s")) == (
        "exit 0 but 3 failed"
    )
    assert count_mismatch(0, parse_summaries("3 failed, 1 error, 2 passed in 1s")) == (
        "exit 0 but 3 failed, 1 errors"
    )
    assert count_mismatch(1, parse_summaries("3 failed in 1.0s")) is None
    assert count_mismatch(0, parse_summaries("5 passed in 1.0s")) is None
    assert count_mismatch(0, None) is None


def _baseline(ran, cmd="pytest"):
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(
            Story(
                id="old",
                title="old",
                status=StoryStatus.DONE,
                verify_result=json.dumps(
                    {"passed": True, "command": cmd, "counts": {"ran": 1753}}
                ),
            )
        )
        db.add(Story(id="new", title="new", status=StoryStatus.EXECUTING))
        db.commit()
    fake = SimpleNamespace(engine=engine)
    return runner_mod.StoryRunner._verify_baseline_flag(fake, "new", cmd, ran, 2.0, "/nonexistent")


def test_baseline_flags_clear_drop_only():
    flag = _baseline(1500)
    assert flag == {"main_ran": 1753, "flag": "ran 1500 tests, main ran 1753"}
    assert _baseline(1800) is None


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest --affected",
        "sh t.sh '--affected'",
        'sh t.sh "--affected"',
        "sh t.sh --affected=origin/main",
        "cd a && sh t.sh --affected; npm test",
        "(sh t.sh --affected)",
        'sh -c "sh t.sh --affected"',
    ],
)
def test_baseline_skips_a_test_selection(cmd):
    assert _baseline(1500, cmd) is None


@pytest.mark.parametrize(
    "cmd", ["pytest", "pytest --affected-foo", "pytest --unaffected", "pytest x--affected"]
)
def test_baseline_compares_without_the_exact_flag(cmd):
    assert _baseline(1500, cmd)["main_ran"] == 1753


def test_baseline_main_ran_is_baseline_not_expected(monkeypatch):
    diff = (
        "--- a/tests/test_x.py\n"
        "+++ b/tests/test_x.py\n"
        "@@ -1,0 +1,4 @@\n"
        "+def test_a():\n"
        "+    pass\n"
        "+async def test_b():\n"
        "+    pass\n"
    )
    monkeypatch.setattr(runner_mod.workspaces, "diff", lambda *a, **k: diff)
    result = _baseline(1500)
    assert result["main_ran"] == 1753
    assert result["main_ran"] != 1753 + 2
    assert result == {"main_ran": 1753, "flag": "ran 1500 tests, main ran 1753"}


NOISE = "".join(
    f"   Downloading pkg{i}\n Downloaded pkg{i}\n      Built pkg{i}\n" for i in range(300)
)
FAILS = [
    "FAILED tests/test_a.py::test_one - assert 1 == 2",
    "FAILED tests/test_b.py::test_two - AssertionError",
]


def _two_lane_fixture() -> str:
    durations = "".join(f"0.{i % 100:02d}s call tests/test_x.py::test_{i}\n" for i in range(900))
    lane1 = (
        "tests/test_a.py F\n"
        + "E   assert 1 == 2\nE    +  where 1 = f()\n"
        + "\n".join(FAILS)
        + "\n"
        + NOISE
        + durations
        + "2 failed, 10 passed in 3.0s\n"
    )
    return lane1 + "lane two\n5 passed in 1.0s\n"


def test_failed_lines_survive_in_every_view():
    out = _two_lane_fixture()
    assert len(out) > 40_000
    stored = trim_output(out)
    assert len(stored) <= 4000
    for line in FAILS:
        assert line in stored
    assert "E   assert 1 == 2" in stored
    assert "2 failed, 10 passed in 3.0s" in stored and "5 passed in 1.0s" in stored
    review = trim_output(stored, cap=1500)
    for line in FAILS:
        assert line in review
    assert "Downloading" not in stored


def test_green_output_is_old_algorithm_on_noise_free_text():
    body = "".join(f"line {i} {'z' * 40}\n" for i in range(400))
    out = body[:3000] + NOISE + "1 passed in 1.0s\n" + body[3000:]
    clean = "".join(
        ln
        for ln in out.splitlines(keepends=True)
        if not ln.strip().startswith(("Downloading ", "Downloaded ", "Built "))
    )
    head, tail = clean[:1500], clean[-2500:]
    tail_start = len(clean) - 2500
    middle = [
        line for pos, line, _ in _summary_lines(clean) if 1500 <= pos < tail_start
    ]
    expected = head + f"\n... [{tail_start - 1500} chars omitted] ...\n"
    expected += "\n".join(middle) + "\n... [end of kept summary lines] ...\n" if middle else ""
    expected += tail
    assert trim_output(out) == expected
    exact = "a" * 4000
    assert trim_output(exact) == exact
    noisy = "Downloading x\n" * 100
    assert trim_output(noisy[:4000]) == noisy[:4000]


def test_failed_line_caps_and_noise_anchoring():
    keepers = "Built-in thing\ntest_building ok\n  BuildingX\n"
    many = "".join(f"FAILED t.py::t{i} - {'m' * 500}\n" for i in range(250))
    out = keepers + many + "250 failed in 1.0s\n" + "pad\n" * 3000
    res = trim_output(out, cap=4000)
    failed = [ln for ln in res.splitlines() if ln.startswith("FAILED ")]
    assert failed and all(len(ln) <= 300 for ln in failed)
    assert len(failed) <= 200
    assert "250 failed in 1.0s" in res
    short = keepers + "Downloading x\n" + "q" * 4000
    kept = trim_output(short)
    for k in keepers.splitlines():
        assert k in kept
    assert "Downloading x" not in kept


def _red_fixture(line_len: int) -> tuple[str, list[str]]:
    failed = []
    for i in range(12):
        head = f"FAILED tests/test_x.py::test_{i} - "
        failed.append(head + "p" * (line_len - len(head)))
    out = (
        "filler line\n" * 400
        + "\n".join(failed)
        + "\n12 failed in 1.0s\n"
        + "more filler\n" * 400
    )
    return out, failed


def test_red_run_respects_cap_when_block_just_fits():
    out, failed = _red_fixture(90)
    block_len = sum(len(ln) + 1 for ln in failed) + len("12 failed in 1.0s\n")
    assert 900 <= block_len <= 1500
    res = trim_output(out, cap=1500)
    assert len(res) <= 1500
    for ln in failed + ["12 failed in 1.0s"]:
        assert ln in res


def test_red_run_block_plus_markers_over_cap():
    out, failed = _red_fixture(122)
    block_len = sum(len(ln) + 1 for ln in failed)
    assert 1440 <= block_len <= 1500
    res = trim_output(out, cap=1500)
    assert len(res) <= 1500
    for ln in failed:
        assert ln in res


def test_failed_tests_reads_failed_and_error_ids():
    out = (
        "\x1b[31mFAILED\x1b[0m tests/a.py::test_one - assert 0\n"
        "ERROR tests/a.py::test_two - fixture broke\n"
        "ERROR tests/b.py - ImportError: nope\n"
        "FAILED tests/a.py::test_one - assert 0\n"
        "ERROR    root:x.py:5 captured log message\n"
        "FAILED tests/a.py::test_p[a b]\n"
    )
    assert failed_tests(out) == (
        ["tests/a.py::test_one", "tests/a.py::test_two", "tests/b.py", "tests/a.py::test_p[a b]"],
        0,
    )
    assert failed_tests_block([], 0) == ""


def test_failed_tests_caps_at_fifty():
    out = "".join(f"FAILED t.py::test_{n}\n" for n in range(60))
    ids, omitted = failed_tests(out)
    assert ids == [f"t.py::test_{n}" for n in range(50)]
    assert omitted == 10
    block = failed_tests_block(ids, omitted)
    assert block.startswith("## Failing tests (60)\nt.py::test_0\n")
    assert block.endswith("\n... and 10 more")
