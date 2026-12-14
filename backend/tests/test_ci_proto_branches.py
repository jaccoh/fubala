"""CI runs on proto/** PRs; the land job lands them on their own base and never auto-lands a promote PR."""

from pathlib import Path

import yaml

CI = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"


def _load():
    wf = yaml.safe_load(CI.read_text())
    triggers = wf.get(True) or wf["on"]  # PyYAML parses the `on:` key as True
    run = "\n".join(s.get("run", "") for s in wf["jobs"]["land"]["steps"])
    return triggers, run


def test_triggers():
    triggers, _ = _load()
    assert {"main", "proto/**"} <= set(triggers["pull_request"]["branches"])
    assert triggers["push"]["branches"] == ["main"]


def test_land_merges_its_own_base():
    _, run = _load()
    assert 'BASE="${{ gitea.event.pull_request.base.ref }}"' in run
    assert "origin/${BASE}" in run
    assert "origin/main" not in run


def test_promote_guard_before_pod():
    _, run = _load()
    arm = run.index("main:proto/*)")
    pod = run.index("kubectl -n gitea apply")
    # the arm itself parks the PR: message, then exit 0, before the next case terminator
    body = run[arm : run.index("esac", arm)]
    assert "waiting for coordinator" in body
    assert "exit 0" in body
    assert 'case "${BASE}:${BR}" in' in run[:arm]
    assert arm < run.index("filename") < pod
    assert arm < pod


def test_dispatch_only_for_main():
    _, run = _load()
    cond = run.index('if [ "${BASE}" = "main" ]; then')
    dispatch = run.index("workflows/build.yaml/dispatches")
    assert cond < dispatch < run.index("else", cond)
