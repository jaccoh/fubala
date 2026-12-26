"""Azure DevOps completion: merge_pull, pull_files and the land call site,
over a stubbed urlopen with a known PAT."""

import io
import json
import logging
import urllib.error

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app import azure_devops, pr, runner
from app import forge as forge_mod
from app.azure_devops import AzureDevOpsForge
from app.models import Project, ProjectDelivery, Story, StoryEvent, StoryStatus

ORG = "https://dev.azure.com/acme"
REPO = "proj/repo"
PAT = "s3cr3t-pat-value"
SHA = "abc123"
PR = f"{ORG}/proj/_apis/git/repositories/repo/pullrequests/7"


class _Resp:
    def __init__(self, body):
        self._b = json.dumps(body).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _stub(monkeypatch, routes):
    """routes: (method, url-without-query) -> list of bodies/ints (HTTP error)."""
    sent = []

    def fake(request, timeout=None):
        key = (request.get_method(), request.full_url.split("?")[0])
        sent.append((request.get_method(), request.full_url, request.data))
        out = routes[key]
        item = out.pop(0) if len(out) > 1 else out[0]
        if isinstance(item, int):
            raise urllib.error.HTTPError(
                request.full_url, item, "err", {}, io.BytesIO(b"refused")
            )
        return _Resp(item)

    monkeypatch.setattr(azure_devops.urllib.request, "urlopen", fake)
    return sent


def _pull(status):
    return {"status": status, "lastMergeSourceCommit": {"commitId": SHA}}


def test_merge_sends_squash_patch_without_bypass(monkeypatch):
    sent = _stub(monkeypatch, {("GET", PR): [_pull("active")], ("PATCH", PR): [{}]})
    AzureDevOpsForge().merge_pull(ORG, REPO, PAT, 7, SHA)
    method, url, data = sent[-1]
    assert method == "PATCH" and url.endswith("?api-version=7.1")
    body = json.loads(data)
    assert body["status"] == "completed"
    assert body["lastMergeSourceCommit"] == {"commitId": SHA}
    assert body["completionOptions"] == {"mergeStrategy": "squash", "deleteSourceBranch": True}
    assert "bypassPolicy" not in json.dumps(body) and "bypassReason" not in json.dumps(body)


def test_completed_pr_sends_no_patch_and_is_idempotent(monkeypatch):
    sent = _stub(monkeypatch, {("GET", PR): [_pull("completed")]})
    forge = AzureDevOpsForge()
    forge.merge_pull(ORG, REPO, PAT, 7, SHA)
    forge.merge_pull(ORG, REPO, PAT, 7, SHA)
    assert all(m == "GET" for m, _, _ in sent)


def test_patch_error_on_completed_reread_returns(monkeypatch):
    _stub(monkeypatch, {("GET", PR): [_pull("active"), _pull("completed")], ("PATCH", PR): [400]})
    AzureDevOpsForge().merge_pull(ORG, REPO, PAT, 7, SHA)


def test_force_unsupported_sends_nothing(monkeypatch):
    sent = _stub(monkeypatch, {})
    with pytest.raises(pr.PullRequestError, match="force"):
        AzureDevOpsForge().merge_pull(ORG, REPO, PAT, 7, SHA, force=True)
    assert sent == []


@pytest.mark.parametrize(
    "code,exc", [(403, pr.ProtectedFilesError), (400, pr.PullRequestError)]
)
def test_patch_errors_map(monkeypatch, caplog, code, exc):
    _stub(monkeypatch, {("GET", PR): [_pull("active")], ("PATCH", PR): [code]})
    caplog.set_level(logging.DEBUG)
    with pytest.raises(exc) as info:
        AzureDevOpsForge().merge_pull(ORG, REPO, PAT, 7, SHA)
    if code == 400:
        assert not isinstance(info.value, pr.ProtectedFilesError)
    blob = str(info.value) + caplog.text
    assert PAT not in blob and azure_devops._basic(PAT) not in blob


def test_pull_files_reads_last_iteration(monkeypatch):
    _stub(
        monkeypatch,
        {
            ("GET", f"{PR}/iterations"): [{"value": [{"id": 1}, {"id": 3}, {"id": 2}]}],
            ("GET", f"{PR}/iterations/3/changes"): [
                {
                    "changeEntries": [
                        {"item": {"path": "/a/b.py"}},
                        "junk",
                        {"item": {"path": "/.gitea/x"}},
                    ]
                }
            ],
        },
    )
    assert AzureDevOpsForge().pull_files(ORG, REPO, PAT, 7) == ["a/b.py", ".gitea/x"]


def test_pull_files_no_iterations(monkeypatch):
    _stub(monkeypatch, {("GET", f"{PR}/iterations"): [{"value": []}]})
    assert AzureDevOpsForge().pull_files(ORG, REPO, PAT, 7) == []


# ---- runner ---------------------------------------------------------------


class _Forge:
    supports_land_job_off = False

    def __init__(self, files=(), up_to_date=None, unsupported=False):
        self.calls = []
        self.files = list(files)
        self.up_to_date = up_to_date
        self.unsupported = unsupported
        self.merged = False

    def ci_paths(self):
        return AzureDevOpsForge().ci_paths()

    def get_pull(self, *a, **k):
        return {"merged": self.merged, "mergeable": True, "state": "open", "head_sha": SHA}

    def combined_status(self, *a, **k):
        return "success"

    def pull_files(self, *a, **k):
        return self.files

    def branch_head(self, *a, **k):
        return None

    def compare_merge_base(self, *a, **k):
        return None

    def update_branch(self, *a, **k):
        self.calls.append("update_branch")
        if self.unsupported:
            raise forge_mod.ForgeUnsupported("update_branch")
        if self.up_to_date:
            raise pr.PullRequestUpToDateError("up to date")

    def merge_pull(self, *a, **k):
        self.calls.append("merge_pull")


@pytest.fixture
def landing(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text(PAT + "\n")
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
    with Session(engine) as db:
        project = Project(
            name="p", root=str(tmp_path), delivery=ProjectDelivery.PUSH,
            pr_api_base=ORG, pr_repo=REPO, pr_base_branch="main", pr_token_file=str(token),
        )
        db.add(project)
        db.commit()
        story = Story(
            title="t", status=StoryStatus.LANDING, project_id=project.id, pr_index=7,
            pr_url="https://x/7", pushed_sha=SHA,
        )
        db.add(story)
        db.commit()
        yield db, story


def _notes(db, story):
    rows = db.exec(select(StoryEvent).where(StoryEvent.story_id == story.id)).all()
    return [json.loads(r.data) for r in rows if r.kind == "note"]


def _poll(db, story, forge, monkeypatch, times=2):
    monkeypatch.setattr(forge_mod, "forge_for", lambda project: forge)
    for _ in range(times):
        runner._watch_one_landing(db, story)


@pytest.mark.usefixtures("stub_proof")
def test_ado_completion_stays_landing_until_get_pull_completed(landing, monkeypatch):
    db, story = landing
    forge = _Forge(unsupported=True)
    _poll(db, story, forge, monkeypatch)
    assert forge.calls.count("merge_pull") == 1
    assert story.status == StoryStatus.LANDING
    assert any(n.get("completion_requested") for n in _notes(db, story))
    forge.merged = True
    _poll(db, story, forge, monkeypatch, times=1)
    assert story.status == StoryStatus.DONE


@pytest.mark.parametrize("path", ["azure-pipelines.yml", ".azure-pipelines/x.yml"])
def test_ado_ci_path_pr_never_merges(landing, monkeypatch, path):
    db, story = landing
    forge = _Forge(files=[path], unsupported=True)
    _poll(db, story, forge, monkeypatch, times=4)
    assert "merge_pull" not in forge.calls
    assert story.status == StoryStatus.LANDING
    assert any(n.get("ci_pr_green") for n in _notes(db, story))


@pytest.mark.usefixtures("stub_proof")
def test_gitea_up_to_date_merges_and_is_done(landing, monkeypatch):
    db, story = landing
    forge = _Forge(up_to_date=True)
    _poll(db, story, forge, monkeypatch)
    assert forge.calls == ["update_branch", "merge_pull"]
    assert story.status == StoryStatus.DONE


def test_gitea_accepted_update_goes_to_race_state(landing, monkeypatch):
    db, story = landing
    forge = _Forge()
    _poll(db, story, forge, monkeypatch)
    assert forge.calls == ["update_branch"]
    assert story.status == StoryStatus.LANDING
    assert story.land_state.startswith(runner._LAND_RACE)


def test_touches_ci_paths():
    t = forge_mod.touches_ci_paths
    assert t([".gitea", "a"], (".gitea/",))
    assert t([".gitea/ci.yml"], (".gitea/",))
    assert not t([".gitea.yml", "x/.gitea/a"], (".gitea/",))
    assert t(["azure-pipelines.yml"], ("azure-pipelines.yml",))
    assert not t(["azure-pipelines.yml/x", "azure-pipelines.yml2"], ("azure-pipelines.yml",))
    assert not t([], (".gitea/",))


def test_forge_ci_paths():
    assert forge_mod.GiteaForge().ci_paths() == (".gitea/",)
    assert AzureDevOpsForge().ci_paths() == ("azure-pipelines.yml", ".azure-pipelines/")
