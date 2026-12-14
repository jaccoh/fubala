"""Guard: no DB session is held across an await on the event loop.

A session held across an await keeps its pool connection checked out for as
long as the awaited thing takes (a model call, a git sync, a pod): with any
number of stories in flight that exhausts the pool (12 Nov 2026 incident).
Inside any `async def`, an `await`, `async for` or `async with` lexically
inside a `with session_scope(...)` / `with Session(...)` block is a violation.
"""

import ast
from pathlib import Path

APP = Path(__file__).resolve().parent.parent / "app"
SESSION_CALLS = {"session_scope", "Session"}


def _opens_session(item: ast.withitem) -> bool:
    call = item.context_expr
    if not isinstance(call, ast.Call):
        return False
    fn = call.func
    name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else ""
    return name in SESSION_CALLS


def _awaits_in(nodes: list[ast.stmt]) -> list[int]:
    """Lines of await/async for/async with in these statements, not counting
    nested function bodies (they run later, outside the session)."""
    lines: list[int] = []
    stack: list[ast.AST] = list(nodes)
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        if isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
            lines.append(node.lineno)
        stack.extend(ast.iter_child_nodes(node))
    return lines


def _violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    rel = path.relative_to(APP.parent)
    found: set[int] = set()
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        stack: list[ast.AST] = list(fn.body)
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            if isinstance(node, ast.With) and any(_opens_session(i) for i in node.items):
                found.update(_awaits_in(node.body))
                continue
            stack.extend(ast.iter_child_nodes(node))
    return [f"{rel}:{line}" for line in sorted(found)]


def test_no_session_held_across_await():
    violations = [v for p in sorted(APP.rglob("*.py")) for v in _violations(p)]
    assert not violations, "session held across await:\n" + "\n".join(violations)
