"""Retention of the data volume: selection, sweep, preview and settings.

Race: a test overwrote the live test.db-wal (SQLite disk I/O error). Fix: it
uses its own backup sidecar test.db.bak-2-wal. 30/30: cd backend && for i in
$(seq 30); do uv run pytest -q -n 4 tests/test_headless.py
tests/test_unland_per_pr.py tests/test_retention.py || break; done"""

import json
import logging
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session, select

from app import retention, workspaces
from app.models import Project, Story, StoryEvent
from app.settings_store import load_settings

DAY = 86400


@pytest.fixture
def env(client, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(retention, "_home", lambda: home)
    repo = tmp_path / "repo"
    repo.mkdir()
    for cmd in (
        ["init", "-q"],
        ["config", "user.email", "t@t"],
        ["config", "user.name", "t"],
        ["commit", "-q", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, capture_output=True)
    # ignored: unsaved files would keep a worktree
    (repo / ".git" / "info" / "exclude").write_text("blob.bin\n")
    engine = client.app.state.engine
    with Session(engine) as db:
        db.add(Project(id="p1", name="p", root=str(repo)))
        db.commit()
    return type(
        "Env",
        (),
        {"client": client, "engine": engine, "repo": repo, "data": tmp_path, "home": home},
    )


def add_story(env, sid, status, age_days=0):
    with Session(env.engine) as db:
        db.add(
            Story(
                id=sid,
                title=sid,
                status=status,
                project_id="p1",
                updated_at=datetime.now(UTC) - timedelta(days=age_days),
            )
        )
        db.commit()


def add_worktree(env, sid):
    wt, _, _ = workspaces.create(str(env.repo), sid)
    (wt / "blob.bin").write_bytes(b"x" * 1000)
    return wt


def age(path, days):
    t = datetime.now(UTC).timestamp() - days * DAY
    os.utime(path, (t, t))


def add_transcript(env, sid, name, days):
    d = env.data / "headless" / sid
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_text("{}\n")
    age(f, days)
    return f


def candidates(env, area, **settings):
    s = {**load_settings(env.engine), **settings}
    return [c for c in retention.plan(env.engine, s, set()).candidates if c["area"] == area]


@pytest.mark.parametrize("status", ["in_progress", "human_review", "landing"])
def test_protected_stories_are_never_selected_or_deleted(env, status):
    add_story(env, "s1", status, age_days=400)
    wt = add_worktree(env, "s1")
    age(wt, 400)
    t = add_transcript(env, "s1", "a.jsonl", 400)
    plan = retention.plan(env.engine, load_settings(env.engine), set())
    assert [c for c in plan.candidates if c["story_id"] == "s1"] == []
    retention.sweep(env.engine, load_settings(env.engine), set())
    assert wt.exists() and t.exists()
    assert (env.repo / ".git" / "refs" / "heads" / "fubala" / "s1").exists()


def test_running_and_retryable_stories_are_spared(env):
    add_story(env, "run", "done", age_days=30)
    add_story(env, "bk", "backlog", age_days=30)
    add_story(env, "fl", "failed", age_days=30)
    for sid in ("run", "bk", "fl"):
        add_worktree(env, sid)
    plan = retention.plan(env.engine, load_settings(env.engine), {"run"})
    assert plan.candidates == []


def test_worktree_age_cutoff_done_and_orphan(env):
    add_story(env, "young", "done", age_days=6)
    add_story(env, "old", "superseded", age_days=8)
    for sid in ("young", "old", "orph_y", "orph_o"):
        add_worktree(env, sid)
    age(env.repo / ".fubala-worktrees" / "orph_y", 6)
    age(env.repo / ".fubala-worktrees" / "orph_o", 8)
    found = {c["story_id"]: c for c in candidates(env, "worktrees")}
    assert set(found) == {"old", "orph_o"}
    assert found["old"]["bytes"] >= 1000
    assert "orphan" in found["orph_o"]["reason"]
    retention.sweep(env.engine, load_settings(env.engine), set())
    root = env.repo / ".fubala-worktrees"
    assert not (root / "old").exists() and not (root / "orph_o").exists()
    assert (root / "young").exists() and (root / "orph_y").exists()
    branches = subprocess.run(
        ["git", "-C", str(env.repo), "branch", "--list", "fubala/*"],
        capture_output=True,
        text=True,
    ).stdout
    assert "fubala/old" not in branches and "fubala/young" in branches


def test_branch_only_orphan_ages_by_commit_date(env):
    subprocess.run(["git", "-C", str(env.repo), "branch", "fubala/ghost"], check=True)
    assert candidates(env, "worktrees") == []
    found = candidates(env, "worktrees", retention_worktree_days=1)
    assert found == []  # the commit is fresh
    old = datetime.now(UTC) - timedelta(days=9)
    stamp = old.strftime("%Y-%m-%dT%H:%M:%S+0000")
    subprocess.run(
        ["git", "-C", str(env.repo), "commit", "-q", "--allow-empty", "-m", "old"],
        check=True,
        env={**os.environ, "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_DATE": stamp},
    )
    subprocess.run(["git", "-C", str(env.repo), "branch", "-f", "fubala/ghost", "HEAD"], check=True)
    assert [c["story_id"] for c in candidates(env, "worktrees")] == ["ghost"]


def test_headless_cutoff_and_served_transcript_kept(env):
    add_story(env, "young", "done", age_days=1)
    add_story(env, "old", "done", age_days=30)
    add_transcript(env, "young", "a.jsonl", 13)
    served = add_transcript(env, "old", "b.jsonl", 20)
    extra = add_transcript(env, "old", "c.jsonl", 15)
    orphan = add_transcript(env, "gone", "d.jsonl", 15)
    with Session(env.engine) as db:
        db.add(
            StoryEvent(
                story_id="old",
                kind="note",
                data=json.dumps({"headless_transcript": True, "path": str(served)}),
            )
        )
        db.commit()
    found = {Path(c["path"]).name for c in candidates(env, "headless")}
    assert found == {"c.jsonl", "d.jsonl"}
    retention.sweep(env.engine, load_settings(env.engine), set())
    assert served.exists()
    assert not extra.exists() and not orphan.exists() and not orphan.parent.exists()
    assert (env.data / "headless" / "young" / "a.jsonl").exists()


def test_db_backup_cutoff_spares_the_db(env):
    young = env.data / "test.db.bak-1"
    old = env.data / "test.db.bak-2"
    for f in (young, old):
        f.write_text("x" * 10)
    age(young, 13)
    age(old, 15)
    # never write the live DB's sidecars (test.db-wal): that was the disk I/O error race
    wal = env.data / "test.db.bak-2-wal"
    wal.write_text("w")
    age(wal, 99)
    assert [Path(c["path"]).name for c in candidates(env, "db_backups")] == ["test.db.bak-2"]
    retention.sweep(env.engine, load_settings(env.engine), set())
    assert young.exists() and not old.exists() and wal.exists()
    if env.engine.dialect.name == "sqlite":
        assert (env.data / "test.db").exists()
    else:
        with Session(env.engine) as db:
            assert db.exec(select(Project).where(Project.id == "p1")).first() is not None


def test_caches_listed_only_over_the_limit(env, caplog):
    (env.home / ".cache").mkdir()
    (env.home / ".cache" / "blob").write_bytes(b"x" * 4096)
    assert candidates(env, "caches") == []
    found = candidates(env, "caches", retention_cache_limit_gib=1e-6)
    assert len(found) == 1 and found[0]["bytes"] >= 4096
    with caplog.at_level(logging.INFO, logger="app.retention"):
        retention.sweep(
            env.engine, {**load_settings(env.engine), "retention_cache_limit_gib": 1e-6}, set()
        )
    assert (env.home / ".cache" / "blob").exists()  # unknown content is never deleted


def test_preview_deletes_nothing(env):
    add_story(env, "old", "done", age_days=30)
    wt = add_worktree(env, "old")
    t = add_transcript(env, "old", "x.jsonl", 30)
    bak = env.data / "test.db.bak-1"
    bak.write_text("b")
    age(bak, 30)
    body = env.client.get("/api/v1/settings/retention/preview").json()
    areas = {c["area"] for c in body["candidates"]}
    assert {"worktrees", "headless", "db_backups"} <= areas
    assert all("bytes" in c for c in body["candidates"])
    assert body["total_bytes"] > 0
    assert wt.exists() and t.exists() and bak.exists()


def test_sweep_skips_a_story_that_became_protected(env, monkeypatch):
    add_story(env, "s1", "done", age_days=30)
    wt = add_worktree(env, "s1")
    chosen = retention.plan(env.engine, load_settings(env.engine), set())
    assert chosen.candidates
    with Session(env.engine) as db:
        story = db.get(Story, "s1")
        story.status = "queued"
        db.add(story)
        db.commit()
    monkeypatch.setattr(retention, "plan", lambda *a, **k: chosen)
    retention.sweep(env.engine, load_settings(env.engine), set())
    assert wt.exists()


def test_sweep_logs_a_summary_with_counts_and_bytes(env, caplog):
    add_story(env, "old", "done", age_days=30)
    add_worktree(env, "old")
    add_transcript(env, "gone", "d.jsonl", 20)
    with caplog.at_level(logging.INFO, logger="app.retention"):
        done = retention.sweep(env.engine, load_settings(env.engine), set())
    summary = [r.getMessage() for r in caplog.records if "retention sweep:" in r.getMessage()]
    assert len(summary) == 1
    assert "worktrees 1 removed" in summary[0] and "headless 1 removed" in summary[0]
    assert "total" in summary[0]
    assert done["worktrees"]["bytes"] >= 1000
    removed = [r for r in caplog.records if "retention: removed" in r.getMessage()]
    assert len(removed) == 2


def test_disk_usage_areas(env):
    add_transcript(env, "s1", "a.jsonl", 0)
    body = env.client.get("/api/v1/settings/disk-usage").json()
    assert body["headless"] > 0
    assert str(env.repo) in body["repos"]["roots"]
    assert body["repos"]["total"] == sum(body["repos"]["roots"].values())
    if env.engine.dialect.name == "sqlite":
        assert body["db"] > 0 and body["db_location"] == "file"
    else:
        assert body["db"] is None and body["db_location"] == "external"
    for v in (body["repos"]["total"], body["headless"], body["home_caches"]):
        assert isinstance(v, int)


def test_retention_settings_defaults_and_validation(client):
    body = client.get("/api/v1/settings").json()
    assert body["retention_worktree_days"] == 7
    assert body["retention_headless_days"] == 14
    assert body["retention_cache_limit_gib"] == 3.0
    assert body["retention_db_backup_days"] == 14
    assert body["retention_enabled"] is True
    for bad in (
        {"retention_worktree_days": 0},
        {"retention_headless_days": 366},
        {"retention_db_backup_days": 0},
        {"retention_cache_limit_gib": 0.4},
        {"retention_cache_limit_gib": 101},
    ):
        assert client.patch("/api/v1/settings", json=bad).status_code == 422
    ok = client.patch("/api/v1/settings", json={"retention_cache_limit_gib": 0.5})
    assert ok.json()["retention_cache_limit_gib"] == 0.5


def test_run_cache_cmd_refuses_paths_outside_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: calls.append(argv))
    monkeypatch.setattr(retention.shutil, "which", lambda name: "/usr/bin/" + name)
    env = {
        "UV_CACHE_DIR": str(tmp_path / "elsewhere" / "uv"),
        "npm_config_cache": str(home / ".npm"),
    }
    retention._run_cache_cmd(["uv", "cache", "clean"], env, home)
    assert calls == []
