from pathlib import Path

from app.review_evidence import CHECKLIST_ITEMS, parse_mutations

PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "code_reviewer.md"


def _text() -> str:
    return PROMPT.read_text(encoding="utf-8")


def test_axis_five_present():
    text = _text()
    assert "Unrequested code and duplication" in text
    assert "advisory" in text
    assert "file:line" in text


def test_reject_rule_mentions_control_safety_paths():
    assert "control/safety path" in _text()


def test_verdict_format_unchanged():
    text = _text()
    assert "VERDICT: APPROVED" in text
    assert "VERDICT: REJECTED - <one-line reason>" in text


def test_prompt_stays_small():
    assert len(_text().splitlines()) <= 140


def test_checklist_items_are_headings_in_the_prompt():
    text = _text()
    for item in CHECKLIST_ITEMS:
        assert f"### {item}" in text


def test_move_check_and_static_findings_explained():
    text = _text()
    for term in (
        "MOVE CHECK",
        "STATIC FINDINGS",
        "move_only",
        "refactor",
        "ruff",
        "mypy",
        "COMPLEXITY",
        "vulture",
        "radon",
        "lizard",
        "SECURITY FINDINGS",
        "bandit",
        "semgrep",
    ):
        assert term in text


def test_mutations_example_names_real_files_from_the_repository_root():
    root = PROMPT.parents[2]
    _found, entries = parse_mutations(_text())
    assert any(e.get("tests") for e in entries)
    for entry in entries:
        for name in (entry["path"], *entry.get("tests", [])):
            assert not Path(name).is_absolute() and (root / name).is_file(), name
