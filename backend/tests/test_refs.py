"""Story refs: validation, staging outside the repo, read-only grants."""

import subprocess
from pathlib import Path

import pytest
from sqlmodel import Session, select
from test_proc_groups import _make_runner

from app import headless, refs, workspaces
from app.models import Story, StoryNote, StoryStatus
from app.providers import claude_code as cc


def _repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True)
    return path


@pytest.fixture
def world(client, tmp_path, monkeypatch):
    monkeypatch.setattr(refs, "refs_base", lambda: tmp_path / "data" / "refs")
    ems = _repo(tmp_path / "ems", {"docs/x.md": "design x\n", "docs/other.md": "other\n"})
    infra = _repo(tmp_path / "homelab2", {"README.md": "infra\n"})
    (ems / "docs" / "x.md").write_text("DIRTY checkout edit\n")  # staged copy must ignore it
    ids = {}
    for name, root in (("ems", ems), ("homelab2", infra)):
        res = client.post("/api/v1/projects", json={"name": name, "root": str(root)})
        assert res.status_code == 201, res.text
        ids[name] = res.json()["id"]
    return client, ids, {"ems": ems, "homelab2": infra}


def _ems_story(client, ids, spec="## Goal\napproved design\n"):
    # DONE, not EXECUTING: the live scheduler resumes EXECUTING stories and would move this one.
    body = {"title": "ems", "project_id": ids["ems"]}
    sid = client.post("/api/v1/stories", json=body).json()["id"]
    with Session(client.app.state.engine) as db:
        story = db.get(Story, sid)
        story.spec, story.status = spec, StoryStatus.DONE
        db.add(story)
        db.commit()
    return sid


def test_create_accepts_refs_and_returns_them(world):
    client, ids, _ = world
    ems_story = _ems_story(client, ids)
    refs_in = ["ems:docs/x.md", f"story:{ems_story}"]
    res = client.post(
        "/api/v1/stories",
        json={"title": "infra", "project_id": ids["homelab2"], "refs": refs_in},
    )
    assert res.status_code == 201, res.text
    assert res.json()["refs"] == refs_in
    patched = client.patch(
        f"/api/v1/stories/{res.json()['id']}", json={"refs": ["ems:docs/other.md"]}
    )
    assert patched.status_code == 200 and patched.json()["refs"] == ["ems:docs/other.md"]


@pytest.mark.parametrize(
    "ref",
    [
        "nope:docs/x.md", "homelab2:README.md", "ems:/etc/passwd", "ems:../x", "ems:",
        "story:missing", "plain",
    ],  # fmt: skip
)
def test_invalid_refs_are_422(world, ref):
    client, ids, _ = world
    res = client.post(
        "/api/v1/stories", json={"title": "t", "project_id": ids["homelab2"], "refs": [ref]}
    )
    assert res.status_code == 422, res.text


def test_stage_copies_only_named_files_outside_the_repo(world):
    client, ids, roots = world
    ems_story = _ems_story(client, ids)
    directory, manifest = refs.stage(
        client.app.state.engine, "run1", ["ems:docs/x.md", f"story:{ems_story}"]
    )
    with Session(client.app.state.engine) as db:
        assert db.get(Story, ems_story).status == StoryStatus.DONE
    assert (directory / "ems/docs/x.md").read_text() == "design x\n"  # committed, not dirty
    assert (directory / f"story/{ems_story}.md").read_text().startswith("## Goal")
    assert not (directory / "ems/docs/other.md").exists()
    assert all(m["path"] for m in manifest) and manifest[0]["sha"]
    # outside every git tree: neither sibling nor the infra project contains it
    for root in roots.values():
        assert not directory.resolve().is_relative_to(root.resolve())
    block = refs.prompt_block(directory, manifest)
    assert str(directory / "ems/docs/x.md") in block and "design x" not in block
    names = refs.tar_bytes(directory)
    assert b"docs/x.md" in names
    refs.cleanup("run1")
    assert not directory.exists()


def test_stage_never_lands_in_a_diff(world):
    client, ids, roots = world
    infra = str(roots["homelab2"])
    wt, _base, _new = workspaces.create(infra, "s1")
    refs.stage(client.app.state.engine, "s1", ["ems:docs/x.md"])
    assert workspaces.diff(infra, "s1") == ""
    assert not list(wt.rglob("x.md"))


def test_stage_errors_name_the_ref(world):
    client, ids, _ = world
    engine = client.app.state.engine
    with pytest.raises(refs.RefError, match="ems:docs/missing.md"):
        refs.stage(engine, "r", ["ems:docs/missing.md"])
    backlog = client.post("/api/v1/stories", json={"title": "b", "project_id": ids["ems"]}).json()
    with pytest.raises(refs.RefError, match="no approved spec"):
        refs.stage(engine, "r", [f"story:{backlog['id']}"])
    assert not (refs.refs_base() / "r").exists()




def test_non_text_file_ref_is_refused(world):
    client, _, roots = world
    (roots["ems"] / "docs" / "latin1.md").write_bytes(b"caf\xe9\n")
    subprocess.run(["git", "add", "docs/latin1.md"], cwd=roots["ems"], check=True)
    subprocess.run(["git", "commit", "-q", "-m", "latin1"], cwd=roots["ems"], check=True)
    with pytest.raises(refs.RefError, match="not a text file"):
        refs.stage(client.app.state.engine, "r", ["ems:docs/latin1.md"])


def test_cli_argv_carries_add_dir(tmp_path):
    argv = headless.child_argv(
        "p", headless.HeadlessConfig(base_url=None, api_key="k", model="m", add_dirs=("/r",))
    )
    assert argv[argv.index("--add-dir") + 1] == "/r"
    assert "--add-dir" not in headless.child_argv(
        "p", headless.HeadlessConfig(base_url=None, api_key="k", model="m")
    )
    from app.registry import ProviderRegistry

    registry = ProviderRegistry(_make_runner(tmp_path).engine)
    registry.seed_if_empty()
    resolved = registry.resolve("claude-max/claude-sonnet-5-5")
    spec_argv, _env, _prompt = cc.build_cli_session(
        resolved, "tok", [{"role": "user", "content": "x"}],
        cli_tools=cc.READ_ONLY_CLI_TOOLS, add_dirs=["/r"],
    )
    assert spec_argv[spec_argv.index("--add-dir") + 1] == "/r"


def _stage_twice(client, ids, roots, change):
    sid = _ems_story(client, ids)
    runner = client.app.state.story_runner
    blocks = [client.portal.call(runner._stage_refs, sid, ["ems:docs/x.md"])]
    if change:
        (roots["ems"] / "docs" / "x.md").write_text("design x v2\n")
        subprocess.run(["git", "commit", "-q", "-am", "change"], cwd=roots["ems"], check=True)
    blocks.append(client.portal.call(runner._stage_refs, sid, ["ems:docs/x.md"]))
    with Session(client.app.state.engine) as db:
        notes = db.exec(select(StoryNote).where(StoryNote.story_id == sid)).all()
    refs.cleanup(sid)
    return blocks, [n.body for n in notes if n.body.startswith("refs staged: ")]


def test_refs_note_written_once_for_unchanged_refs(world):
    client, ids, roots = world
    blocks, bodies = _stage_twice(client, ids, roots, change=False)
    assert all(b and "docs/x.md" in b for b in blocks)
    assert len(bodies) == 1


def test_refs_note_rewritten_when_sha_changes(world):
    client, ids, roots = world
    blocks, bodies = _stage_twice(client, ids, roots, change=True)
    assert all(blocks)
    assert len(bodies) == 2 and bodies[0] != bodies[1]


def _big_ems(world, text):
    client, ids, roots = world
    ems = roots["ems"]
    (ems / "docs" / "big.md").write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=ems, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "big"], cwd=ems, check=True)


def test_oversized_file_is_staged_with_marker(world):
    client, _, _ = world
    text = "é" * 10_000  # 20,000 bytes; the 16,000 cut falls between characters only by luck
    _big_ems(world, text + "x")
    directory, manifest = refs.stage(client.app.state.engine, "run2", ["ems:docs/big.md"])
    data = (directory / "ems/docs/big.md").read_bytes()
    body = data.decode()  # valid UTF-8
    assert manifest[0]["truncated"] == "16000/20001"
    assert body.endswith(
        "\n[fubala: truncated at 16000 of 20001 bytes; use a repo:<name> ref for the full "
        "file or raise ref_file_cap_bytes]"
    )
    assert body.startswith("é" * 8000 + "\n[fubala")
    assert "(TRUNCATED: 16000 of 20001 bytes)" in refs.prompt_block(directory, manifest)


def test_cut_backs_off_to_a_whole_character(world):
    client, _, _ = world
    _big_ems(world, "x" + "é" * 10_000)  # byte 16000 is mid-character
    directory, manifest = refs.stage(client.app.state.engine, "run3", ["ems:docs/big.md"])
    assert manifest[0]["truncated"] == "15999/20001"
    (directory / "ems/docs/big.md").read_bytes().decode()


def test_small_file_is_staged_unchanged(world):
    client, _, _ = world
    directory, manifest = refs.stage(client.app.state.engine, "run4", ["ems:docs/other.md"])
    assert (directory / "ems/docs/other.md").read_text() == "other\n"
    assert "truncated" not in manifest[0]


def test_cap_setting_moves_the_cut(world):
    from app import settings_store

    client, _, _ = world
    settings_store.save_settings(client.app.state.engine, {"ref_file_cap_bytes": 100})
    _big_ems(world, "a" * 500)
    _, manifest = refs.stage(client.app.state.engine, "run5", ["ems:docs/big.md"])
    assert manifest[0]["truncated"] == "100/500"


def test_oversized_ref_warns_on_create_and_update(world):
    client, ids, _ = world
    _big_ems(world, "a" * 20_000)
    body = {"title": "t", "project_id": ids["homelab2"], "refs": ["ems:docs/big.md"]}
    res = client.post("/api/v1/stories", json=body)
    assert res.status_code == 201, res.text
    (warning,) = res.json()["warnings"]
    assert "ems:docs/big.md" in warning and "20000 bytes" in warning
    ok = client.post("/api/v1/stories", json={**body, "refs": ["ems:docs/x.md"]})
    assert ok.json()["warnings"] == []
    sid = ok.json()["id"]
    patched = client.patch(f"/api/v1/stories/{sid}", json={"refs": ["ems:docs/big.md"]})
    assert patched.status_code == 200 and "20000 bytes" in patched.json()["warnings"][0]
    assert client.patch(f"/api/v1/stories/{sid}", json={"title": "n"}).json()["warnings"] == []


def test_unblocks_ref_validates_and_is_not_staged(world):
    client, ids, _ = world
    sid = _ems_story(client, ids)
    engine = client.app.state.engine
    assert refs.parse(f"unblocks:{sid}") == ("unblocks", sid)
    with pytest.raises(refs.RefError, match="empty story id"):
        refs.parse("unblocks:")
    with Session(engine) as db:
        assert refs.validate(db, None, [f"unblocks:{sid}"]) == [f"unblocks:{sid}"]
        with pytest.raises(refs.RefError, match="unknown story"):
            refs.validate(db, None, ["unblocks:nope"])
        assert refs.blob_size(db, f"unblocks:{sid}") is None
    directory, manifest = refs.stage(engine, "run2", [f"unblocks:{sid}", "ems:docs/x.md"])
    assert [m["ref"] for m in manifest] == ["ems:docs/x.md"]
    refs.cleanup("run2")
