"""Guard: the image's backend venv runs CPython 3.14 (locked wheels for every dependency),
never the newest managed interpreter. Without backend/.python-version in the base-stage COPY,
uv picks 3.15.3, httptools/uvloop have no cp315 wheel, and the build needs a compiler the
image does not have. Checks only the Dockerfile text and .python-version."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "Dockerfile"
PYTHON_VERSION = REPO / "backend" / ".python-version"

NO_CC = "RUN ! command -v cc && ! command -v gcc && ! command -v c++"


def stage(text: str, name: str) -> str:
    m = re.search(rf"^FROM \S+ AS {name}\n(.*?)(?=^FROM |\Z)", text, re.M | re.S)
    return m.group(1) if m else ""


def problems(text: str, pin: str) -> list[str]:
    out: list[str] = []
    base, runtime = stage(text, "base"), stage(text, "runtime")
    head = text.split("uv sync", 1)[0]
    copies = re.findall(r"^COPY (.+?) \./$", head, re.M)
    if not any("backend/.python-version" in c.split() for c in copies):
        out.append("COPY before the first uv sync lacks backend/.python-version")
    if pin.strip() != "3.14":
        out.append("backend/.python-version is not 3.14")
    if not re.search(r"grep -q '\^Python 3\\\.14\\\.' /tmp/venvpyver", text) or (
        ".venv/bin/python -V" not in text
    ):
        out.append("venv Python 3.14 grep missing")
    if not re.search(r"^RUN \S*\.venv/bin/python -I \S*uvicorn_smoke\.py", base, re.M):
        out.append("base stage does not run uvicorn_smoke.py")
    if NO_CC not in base:
        out.append("no-compiler check missing in base")
    if NO_CC not in runtime:
        out.append("no-compiler check missing in runtime")
    if "uv python install 3.12 3.14 3.15.3" not in text:
        out.append("3.15.3 install missing")
    if not re.search(r"grep -q '\^Python 3\\\.15\\\.3\$' /tmp/pyver", text):
        out.append("3.15.3 smoke missing")
    if "ENV FUBALA_EXPECT_PYTHON=3.15.3" not in text:
        out.append("FUBALA_EXPECT_PYTHON=3.15.3 missing")
    return out


def test_real_dockerfile_is_clean():
    assert problems(DOCKERFILE.read_text(), PYTHON_VERSION.read_text()) == []


MUTATIONS = {
    "copy": (
        lambda t, p: (t.replace(" backend/.python-version", ""), p),
        "lacks backend/.python-version",
    ),
    "pin": (lambda t, p: (t, "3.15\n"), "not 3.14"),
    "venv-grep": (
        lambda t, p: (t.replace("'^Python 3\\.14\\.'", "'^Python 3'"), p),
        "grep missing",
    ),
    "smoke-run": (lambda t, p: (t.replace("uvicorn_smoke.py", "other.py"), p), "uvicorn_smoke.py"),
    "no-cc-base": (lambda t, p: (t.replace(NO_CC + "\n", "", 1), p), "missing in base"),
    "no-cc-runtime": (
        lambda t, p: (t[: t.rindex(NO_CC)] + t[t.rindex(NO_CC) + len(NO_CC) :], p),
        "missing in runtime",
    ),
    "install": (lambda t, p: (t.replace("3.12 3.14 3.15.3", "3.12 3.14"), p), "install missing"),
    "py315-smoke": (lambda t, p: (t.replace("Python 3\\.15\\.3$", "Python 3"), p), "smoke missing"),
    "expect": (
        lambda t, p: (t.replace("FUBALA_EXPECT_PYTHON=3.15.3", "FUBALA_EXPECT_PYTHON=3.14"), p),
        "EXPECT",
    ),
}


@pytest.mark.parametrize("name", MUTATIONS)
def test_mutated_dockerfile_is_reported(name: str):
    mutate, needle = MUTATIONS[name]
    text, pin = mutate(DOCKERFILE.read_text(), PYTHON_VERSION.read_text())
    found = problems(text, pin)
    assert any(needle in p for p in found), found
