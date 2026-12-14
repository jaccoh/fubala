"""Push-sync fetch on Azure DevOps sends the PAT through env only."""

import json

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app import azure_devops, runner, workspaces
from app.models import Project, ProjectDelivery, Story, StoryEvent

ORG = "https://dev.azure.com/acme"
PAT = "pat-secret-value-123"


def _make(tmp_path, forge, token_text=PAT):
    token = tmp_path / "token"
    if token_text is not None:
        token.write_text(token_text + "\n")
    engine = create_engine(f"sqlite:///{tmp_path / 'ps.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        project = Project(
            name="p", root=str(tmp_path), delivery=ProjectDelivery.PUSH, forge=forge,
            pr_api_base=ORG, pr_repo="r", pr_base_branch="main", pr_token_file=str(token),
        )
        db.add(project)
        db.commit()
        story = Story(title="t", project_id=project.id)
        db.add(story)
        db.commit()
        ids = (project.id, story.id)
    r = object.__new__(runner.StoryRunner)
    r.engine = engine
    return r, engine, ids


def _notes(engine, story_id):
    with Session(engine) as db:
        rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story_id)).all()
        return [json.loads(x.data) for x in rows if x.kind == "note"]


@pytest.fixture
def calls(monkeypatch):
    rec = {"remote": [], "git": [], "fail": False}

    def fake_remote(repo_row, root, *args, extra_env=None):
        rec["remote"].append((args, dict(extra_env or {})))
        if args[0] == "fetch" and rec["fail"]:
            raise workspaces.WorkspaceError(
                f"git fetch origin: fatal: bad header {(extra_env or {}).get('GIT_CONFIG_VALUE_0')}"
            )
        return ""

    def fake_git(root, *args, **kw):
        rec["git"].append(args)
        if args[:2] == ("remote", "get-url"):
            return "https://dev.azure.com/acme/p/_git/r"
        if args[0] == "symbolic-ref":
            return "refs/remotes/origin/main"
        if args[0] == "rev-parse":
            return "a" * 40
        return ""

    monkeypatch.setattr(workspaces, "_git_remote", fake_remote)
    monkeypatch.setattr(workspaces, "_git", fake_git)
    monkeypatch.setattr(workspaces, "_repo_root", lambda p: workspaces.Path(p))
    return rec


def test_ado_fetch_gets_extra_header_env(tmp_path, calls):
    r, engine, (pid, sid) = _make(tmp_path, "azure_devops")
    r._sync_push_root(pid, sid, str(tmp_path))
    fetch = [e for a, e in calls["remote"] if a[0] == "fetch"]
    assert fetch and fetch[0]["GIT_CONFIG_KEY_0"] == f"http.{ORG}.extraHeader"
    assert fetch[0]["GIT_CONFIG_VALUE_0"] == f"Authorization: {azure_devops._basic(PAT)}"
    assert all(PAT not in " ".join(a) for a, _ in calls["remote"])
    assert all(PAT not in " ".join(a) for a in calls["git"])
    assert _notes(engine, sid) == []


def test_ado_failed_fetch_note_has_no_token(tmp_path, calls, caplog):
    calls["fail"] = True
    r, engine, (pid, sid) = _make(tmp_path, "azure_devops")
    r._sync_push_root(pid, sid, str(tmp_path))
    notes = _notes(engine, sid)
    assert notes and "push-sync: fetch origin failed" in notes[0]["warning"]
    blob = json.dumps(notes) + caplog.text
    assert PAT not in blob and azure_devops._basic(PAT) not in blob


def test_ado_missing_token_file_warns_and_continues(tmp_path, calls):
    r, engine, (pid, sid) = _make(tmp_path, "azure_devops", token_text=None)
    r._sync_push_root(pid, sid, str(tmp_path))
    notes = _notes(engine, sid)
    assert notes and "push-sync:" in notes[0]["warning"]
    assert all("GIT_CONFIG_KEY_0" not in e for _, e in calls["remote"])


def test_gitea_fetch_gets_no_git_config_env(tmp_path, calls):
    r, engine, (pid, sid) = _make(tmp_path, None)
    r._sync_push_root(pid, sid, str(tmp_path))
    assert calls["remote"]
    assert all(not any(k.startswith("GIT_CONFIG_") for k in e) for _, e in calls["remote"])
