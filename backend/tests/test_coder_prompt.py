"""Scope-rule block: the same wording in coder.md and the headless prompts."""

from app.headless import SCOPE_RULES, build_prompt, with_rules
from app.runner import CODER_PROMPT


def test_scope_rules_in_coder_md():
    text = CODER_PROMPT.read_text()
    for rule in SCOPE_RULES:
        assert rule in text


def test_scope_block_is_short():
    assert len(SCOPE_RULES) <= 12
    lines = CODER_PROMPT.read_text().splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("Scope ("))
    end = max(i for i, ln in enumerate(lines) if SCOPE_RULES[-1] in ln)
    assert end - start + 1 <= 12


def test_coder_md_size_guard():
    # Raise this number only on purpose: every line costs coder tokens.
    # 61 -> 67: the "Fail fast" section (failfast.FAIL_FAST_RULES) was added.
    # 67 -> 68: the fail-fast first-pass rule was added.
    assert len(CODER_PROMPT.read_text().splitlines()) <= 68


def test_headless_prompts_carry_scope_rules():
    wr = with_rules("=== CODE REQUEST ===")
    bp = build_prompt(title="t", spec="s")
    for rule in SCOPE_RULES:
        assert rule in wr
        assert rule in bp
    assert with_rules(wr) == wr
