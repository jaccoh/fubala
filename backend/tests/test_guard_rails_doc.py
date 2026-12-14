"""docs/process-guard-rails.md lists every human-only action of the code."""

from __future__ import annotations

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PAGE = REPO / "docs" / "process-guard-rails.md"
INDEX = REPO / "docs" / "README.md"

QUOTES = (
    "Ik wil niet initiatief stoppen ... maar begeleiden en begrenzen",
    "Ik wil ook niet baby sitten",
    "soms hebben epics nieuwe stories nodig .. en dat mag",
)


def guarded_actions() -> set[str]:
    """The first argument of every require_human / require_human_token call."""
    actions: set[str] = set()
    for path in sorted((REPO / "backend" / "app").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("require_human", "require_human_token")
            ):
                continue
            first = node.args[0] if node.args else None
            assert isinstance(first, ast.Constant) and isinstance(first.value, str), (
                f"{path}:{node.lineno}: the action must be a string literal"
            )
            actions.add(first.value)
    return actions


def test_every_guarded_action_is_in_the_page():
    actions = guarded_actions()
    assert actions
    page = PAGE.read_text(encoding="utf-8")
    missing = sorted(a for a in actions if f"`{a}`" not in page)
    assert not missing, f"not in docs/process-guard-rails.md: {missing}"


def test_owner_quotes_are_verbatim():
    page = PAGE.read_text(encoding="utf-8")
    for quote in QUOTES:
        assert quote in page


def test_docs_index_links_the_page():
    assert "(process-guard-rails.md)" in INDEX.read_text(encoding="utf-8")
