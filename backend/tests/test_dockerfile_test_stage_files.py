"""Guard: the Dockerfile `test` stage copies every file under docker/ that a test reads.

Limit: the scan sees `/` path chains only, not paths built through `joinpath`
or plain strings.
"""

from __future__ import annotations

import ast
import posixpath
import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "Dockerfile"
INPUTS = {"Dockerfile", ".gitea/workflows/build.yaml"}


def docker_paths(source: str) -> set[str]:
    """Repo paths under docker/ that the `/` chains of a module name."""
    nodes = ast.walk(ast.parse(source))
    divs = [n for n in nodes if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div)]
    inner = {id(n.left) for n in divs}
    found = set()
    for node in divs:
        if id(node) in inner:
            continue
        parts = []
        while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts.insert(0, node.right)
            node = node.left
        parts.insert(0, node)
        texts = [p.value if isinstance(p, ast.Constant) else None for p in parts]
        texts = [t if isinstance(t, str) else None for t in texts]
        for i, text in enumerate(texts):
            if text is not None and (text == "docker" or text.startswith("docker/")):
                tail = texts[i:]
                # a non-constant part needs the whole directory in front of it
                if None in tail:
                    tail = tail[: tail.index(None)]
                found.add(posixpath.join(*tail))
                break
    return found


def scanned_paths() -> set[str]:
    modules = (REPO / "backend" / "tests").glob("*.py")
    return set().union(*(docker_paths(p.read_text()) for p in modules))


def stage_copies(dockerfile: str) -> list[tuple[str, str]]:
    """(source, absolute target) of every build-context COPY in the `test` stage."""
    stage = re.search(r"^FROM \S+ AS test$(.*?)(?=^FROM |\Z)", dockerfile, re.M | re.S)
    assert stage, "Dockerfile has no test stage"
    copies = []
    for line in stage.group(1).splitlines():
        words = line.split()
        if not words or words[0] != "COPY" or any(w.startswith("--from=") for w in words):
            continue
        *sources, dest = [w for w in words[1:] if not w.startswith("--")]
        for src in sources:
            # WORKDIR of the stage (inherited from base) is /app/backend
            target = posixpath.join("/app/backend", dest)
            if dest.endswith("/") and (REPO / src).is_file():
                target = posixpath.join(target, posixpath.basename(src))
            copies.append((src.rstrip("/"), posixpath.normpath(target)))
    return copies


def uncovered(paths: set[str], dockerfile: str) -> set[str]:
    copies = stage_copies(dockerfile)
    # a file or directory copied to its own place under /app covers what is at or below it
    kept = [src for src, target in copies if target == f"/app/{src}"]
    return {p for p in paths if not any(p == src or p.startswith(f"{src}/") for src in kept)}


def without_copy(dockerfile: str, line: str, replacement: str = "") -> str:
    mutated = dockerfile.replace(f"\n{line}\n", f"\n{replacement}\n")
    assert mutated != dockerfile, line
    return mutated


def test_stage_copies_every_docker_file_the_tests_read():
    paths = scanned_paths()
    assert {"docker/entrypoint.sh", "docker/worker-smoke.sh", "docker/worker.Dockerfile"} <= paths
    assert uncovered(paths, DOCKERFILE.read_text()) == set()


def test_stage_copies_the_inputs_of_the_build_tests():
    assert uncovered(INPUTS, DOCKERFILE.read_text()) == set()


def test_old_single_file_copy_is_reported():
    old = without_copy(
        DOCKERFILE.read_text(),
        "COPY docker /app/docker",
        "COPY docker/worker.Dockerfile /app/docker/worker.Dockerfile",
    )
    assert uncovered(scanned_paths(), old) == {"docker/entrypoint.sh", "docker/worker-smoke.sh"}


@pytest.mark.parametrize(
    ("line", "lost"),
    [
        ("COPY .gitea /app/.gitea", ".gitea/workflows/build.yaml"),
        ("COPY Dockerfile /app/Dockerfile", "Dockerfile"),
    ],
)
def test_removed_input_copy_is_reported(line: str, lost: str):
    assert uncovered(INPUTS, without_copy(DOCKERFILE.read_text(), line)) == {lost}
