"""Scheduled stories, part 2: the open-pull-requests input and the per-schedule gates."""

from __future__ import annotations

import json
from datetime import UTC

import pytest
from conftest import FakeGateway
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlmodel import Session, SQLModel
from test_schedules import DUE, _body, _firings, _project, _schedule, _stories
from test_slots import make_runner

from app import azure_devops, pr, schedules
from app.azure_devops import AzureDevOpsForge
from app.db import init_db
from app.main import _migrate, create_app
from app.models import Schedule, StoryStatus
from app.settings_store import set_api_token

BLOCK = json.dumps({"kind": "open_pull_requests", "head_prefix": "renovate/"})
FAKE_TOKEN = "ghp_" + "a1B2" * 9
SHA = "a" * 40


def _file_diff(path: str, body: str) -> str:
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n{body}\n"


class FakeForge:
    """Read side only; every call is recorded by name."""

    def __init__(self, pulls=(), diffs=None, statuses=None, error=None):
        self.pulls = list(pulls)
        self.diffs = diffs or {}
        self.statuses = statuses or {}
        self.error = error
        self.calls: list[str] = []

    def _op(self, name):
        self.calls.append(name)
        if self.error is not None:
            raise self.error

    def list_open_pulls(self, base_url, repo, token, timeout=None):
        self._op("list_open_pulls")
        assert (base_url, repo, token) == ("https://git.example", "o/r", "tok")
        return self.pulls

    def pull_files(self, base_url, repo, token, index, timeout=None):
        self._op("pull_files")
        return [f"file{index}.txt", "big.lock"]

    def pull_diff(self, base_url, repo, token, index, max_bytes, timeout=None):
        self._op("pull_diff")
        assert max_bytes == schedules.DIFF_FETCH_BYTES
        return self.diffs.get(index, "")

    def combined_status(self, base_url, repo, token, sha, timeout=None):
        self._op("combined_status")
        return self.statuses.get(sha)

    def status_description(self, base_url, repo, token, sha, timeout=None):
        self._op("status_description")
        return "ci / test failed"

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append(name)

        return _record


def _pull(number, ref, sha, title="Update dep") -> dict:
    return {
        "number": number,
        "title": title,
        "head_ref": ref,
        "head_sha": sha,
        "created_at": "2026-11-16T08:00:00Z",
    }


def _setup(tmp_path, monkeypatch, forge, project=None, **schedule):
    token_file = tmp_path / "token"
    token_file.write_text("tok\n")
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(
        runner.engine,
        pr_api_base="https://git.example",
        pr_repo="o/r",
        pr_token_file=str(token_file),
        **(project or {}),
    )
    sid = _schedule(runner.engine, pid, input_block=BLOCK, **schedule)
    monkeypatch.setattr(schedules, "forge_for", lambda project: forge)
    return runner.engine, sid


def test_matching_pulls_are_pasted_into_the_story(tmp_path, monkeypatch):
    big = _file_diff("big.lock", "+" + "x" * 5000)
    forge = FakeForge(
        pulls=[
            _pull(11, "renovate/redis-7", "s11", "Update redis to 7"),
            _pull(12, "renovate/pg-17", "s12", "Update postgres to 17"),
            _pull(13, "fubala/abc", "s13", "A story branch"),
        ],
        diffs={
            11: _file_diff("file11.txt", f"+token = {FAKE_TOKEN}") + big,
            12: _file_diff("file12.txt", "+image: postgres:17"),
        },
        statuses={"s11": "failure", "s12": "success"},
    )
    engine, sid = _setup(tmp_path, monkeypatch, forge, gate_spec="auto", gate_code="auto")

    schedules.fire_due(engine, DUE)

    (story,) = _stories(engine, sid)
    text_ = story.description
    assert text_.startswith(
        "the template\n\n## Open pull requests\n\n### PR #11: Update redis to 7"
    )
    assert "- head branch: renovate/redis-7" in text_
    assert "- age: 3 days" in text_
    assert "- CI status: failure (ci / test failed)" in text_
    assert "- changed files (2): file11.txt, big.lock" in text_
    assert "```diff\ndiff --git a/file11.txt b/file11.txt" in text_
    assert "- diff of big.lock truncated at 4000 bytes" in text_
    assert "x" * 3000 in text_ and "x" * 4000 not in text_
    assert "### PR #12: Update postgres to 17" in text_
    assert "- head branch: renovate/pg-17" in text_
    assert "- CI status: success" in text_
    assert "+image: postgres:17" in text_
    assert "#13" not in text_ and "fubala/abc" not in text_
    # the fake token in the diff is redacted before it is stored
    assert FAKE_TOKEN not in text_ and "[REDACTED" in text_
    # the gates are stamped; nothing is approved or skipped ahead
    assert (story.gate_spec, story.gate_code) == ("auto", "auto")
    assert story.approved_by is None and story.status == StoryStatus.QUEUED
    (firing,) = _firings(engine, sid)
    assert (firing.outcome, firing.story_id) == ("filed", story.id)
    # read-only: only these forge operations were called
    assert set(forge.calls) == {
        "list_open_pulls", "pull_files", "pull_diff", "combined_status", "status_description",
    }
    assert not {"merge_pull", "close_pull", "create_pull_comment"} & set(forge.calls)


def test_total_cap_names_the_omitted_diffs(tmp_path, monkeypatch):
    names = [f"f{i}.txt" for i in range(12)]
    diff = "".join(_file_diff(name, "+" + "y" * 5000) for name in names)
    forge = FakeForge(pulls=[_pull(11, "renovate/a", "s11")], diffs={11: diff})
    engine, sid = _setup(tmp_path, monkeypatch, forge)

    schedules.fire_due(engine, DUE)

    (story,) = _stories(engine, sid)
    assert "- diff of f9.txt truncated at 4000 bytes" in story.description
    assert "- diffs of f10.txt, f11.txt omitted (total cap)" in story.description
    assert "b/f10.txt" not in story.description
    assert "- CI status: none" in story.description


def test_no_matching_pull_request_is_a_skip(tmp_path, monkeypatch):
    forge = FakeForge(pulls=[_pull(13, "fubala/abc", "s13")])
    engine, sid = _setup(tmp_path, monkeypatch, forge)

    schedules.fire_due(engine, DUE)

    assert _stories(engine, sid) == []
    (firing,) = _firings(engine, sid)
    assert (firing.outcome, firing.story_id, firing.reason) == (
        "skipped", None, "skipped: no matching pull request",
    )
    assert forge.calls == ["list_open_pulls"]


@pytest.mark.parametrize(
    "error",
    [
        pr.TransientPullRequestError(f"cannot reach https://git.example: token={FAKE_TOKEN}"),
        schedules.ForgeUnsupported(f"no forge, {FAKE_TOKEN}"),
        OSError(f"disk gone {FAKE_TOKEN}"),
    ],
)
def test_forge_error_is_a_failed_firing_without_retry(tmp_path, monkeypatch, error):
    forge = FakeForge(error=error)
    engine, sid = _setup(tmp_path, monkeypatch, forge)

    schedules.fire_due(engine, DUE)

    assert _stories(engine, sid) == []
    (firing,) = _firings(engine, sid)
    assert firing.outcome == "failed" and firing.story_id is None
    assert firing.reason.startswith("failed: ") and "[REDACTED" in firing.reason
    assert FAKE_TOKEN not in firing.reason
    with Session(engine) as db:
        assert db.get(Schedule, sid).anchor_at.replace(tzinfo=UTC) == DUE
    # the anchor has moved: the same instant makes no second forge call
    schedules.fire_due(engine, DUE)
    assert forge.calls == ["list_open_pulls"]
    assert len(_firings(engine, sid)) == 1


def test_anchor_is_committed_before_the_forge_call(tmp_path, monkeypatch):
    seen: list = []

    class Crashing(FakeForge):
        def list_open_pulls(self, *args, **kwargs):
            with Session(engine) as db:
                seen.append(db.get(Schedule, sid).anchor_at.replace(tzinfo=UTC))
            raise RuntimeError("unexpected")

    engine, sid = _setup(tmp_path, monkeypatch, Crashing())

    schedules.fire_due(engine, DUE)  # the sweep swallows the crash

    assert seen == [DUE]
    with Session(engine) as db:
        assert db.get(Schedule, sid).anchor_at.replace(tzinfo=UTC) == DUE
    assert _stories(engine, sid) == []


def test_missing_token_file_is_a_failed_firing(tmp_path, monkeypatch):
    forge = FakeForge()
    engine, sid = _setup(tmp_path, monkeypatch, forge)
    (tmp_path / "token").unlink()

    schedules.fire_due(engine, DUE)

    (firing,) = _firings(engine, sid)
    assert firing.outcome == "failed" and "cannot read token file" in firing.reason
    assert forge.calls == [] and _stories(engine, sid) == []


def test_gates_default_to_human_even_when_the_project_default_is_auto(tmp_path):
    runner = make_runner(tmp_path, FakeGateway())
    pid = _project(runner.engine, default_gate_spec="auto", default_gate_code="auto")
    sid = _schedule(runner.engine, pid)

    schedules.fire_due(runner.engine, DUE)

    (story,) = _stories(runner.engine, sid)
    assert (story.gate_spec, story.gate_code) == ("human", "human")


def test_migrate_adds_the_gate_columns_as_human(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        for column in ("gate_spec", "gate_code"):
            conn.execute(text(f"ALTER TABLE schedules DROP COLUMN {column}"))
        conn.execute(text(
            "INSERT INTO schedules (id, name, project_id, cron, timezone, title, description,"
            " acceptance, kind, enabled, anchor_at, created_at, updated_at) VALUES ('s1', 'old',"
            " 'p1', '7 9 * * *', 'UTC', 't', '', '', 'code', 1, '2026-11-01 00:00:00',"
            " '2026-11-01 00:00:00', '2026-11-01 00:00:00')"
        ))
    assert "gate_spec" not in {c["name"] for c in inspect(engine).get_columns("schedules")}

    _migrate(engine)

    with Session(engine) as db:
        old = db.get(Schedule, "s1")
        assert (old.gate_spec, old.gate_code) == ("human", "human")


# ---- forges ----------------------------------------------------------------


def test_gitea_list_open_pulls_pages_until_empty(monkeypatch):
    pages = {
        1: [
            {
                "number": 4,
                "title": "Update x",
                "head": {"ref": "renovate/x", "sha": SHA},
                "created_at": "2026-11-16T08:00:00Z",
            }
        ],
        2: [{"number": 5, "title": "y", "head": {"ref": "b", "sha": "c"}, "created_at": None}],
    }
    urls: list[str] = []

    def fake_json(url, token, *, method="GET", timeout=None, body=None):
        urls.append(url)
        return pages.get(len(urls), [])

    monkeypatch.setattr(pr, "_request_json", fake_json)
    pulls = pr.list_open_pulls("https://git.example/", "o/r", "t")
    assert pulls[0] == {
        "number": 4,
        "title": "Update x",
        "head_ref": "renovate/x",
        "head_sha": SHA,
        "created_at": "2026-11-16T08:00:00Z",
    }
    assert [p["number"] for p in pulls] == [4, 5]
    assert urls == [
        f"https://git.example/api/v1/repos/o/r/pulls?state=open&limit=50&page={n}"
        for n in (1, 2, 3)
    ]

    urls.clear()
    monkeypatch.setattr(pr, "_request_json", lambda url, token, **kw: urls.append(url) or pages[1])
    assert len(pr.list_open_pulls("https://git.example", "o/r", "t")) == pr.MAX_PAGES
    assert len(urls) == pr.MAX_PAGES


def test_gitea_pull_diff_keeps_the_head_of_the_response(monkeypatch):
    seen: list = []
    sizes: list = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            sizes.append(size)
            return (b"diff --git a/x b/x\n" + b"+tail" * 100)[:size]

    def fake_urlopen(request, timeout=None):
        seen.append((request.full_url, request.get_method()))
        return Response()

    monkeypatch.setattr(pr.urllib.request, "urlopen", fake_urlopen)
    assert pr.pull_diff("https://git.example", "o/r", "t", 7, 18) == "diff --git a/x b/x"
    assert seen == [("https://git.example/api/v1/repos/o/r/pulls/7.diff", "GET")]
    assert sizes and all(s >= 0 for s in sizes)


def test_gitea_pull_diff_reads_at_most_max_bytes(monkeypatch):
    body = b"x" * 5_000_000
    sizes: list = []
    returned: list[int] = []

    class Response:
        offset = 0

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=None):
            assert size is not None and size >= 0
            sizes.append(size)
            chunk = body[self.offset : self.offset + min(size, 300)]
            self.offset += len(chunk)
            returned.append(len(chunk))
            return chunk

    monkeypatch.setattr(pr.urllib.request, "urlopen", lambda request, timeout=None: Response())
    diff = pr.pull_diff("https://git.example", "o/r", "t", 7, 1000)
    assert len(diff.encode()) <= 1000
    assert sum(returned) <= 1000
    assert len(sizes) > 1


ORG = "https://dev.azure.com/acme"


def _ado(monkeypatch, answer):
    calls: list[tuple[str, str]] = []

    def fake_call(url, pat, method, payload, timeout):
        calls.append((method, url))
        return answer(url)

    monkeypatch.setattr(azure_devops, "_call", fake_call)
    monkeypatch.setattr(azure_devops, "_PR_BY_COMMIT", {})
    return calls


def test_azure_devops_list_open_pulls_maps_fields_and_fills_the_commit_map(monkeypatch):
    def entry(n: int) -> dict:
        return {
            "pullRequestId": n,
            "title": f"Update {n}",
            "sourceRefName": f"refs/heads/renovate/dep-{n}",
            "lastMergeSourceCommit": {"commitId": f"{n:040x}"},
            "creationDate": "2026-11-16T08:00:00.1234567Z",
            "repository": {"project": {"id": "pid-1"}},
        }

    def answer(url):
        skip = int(url.split("$skip=")[1].split("&")[0])
        return {"value": [entry(n) for n in range(skip, min(skip + 100, 101))]}

    calls = _ado(monkeypatch, answer)
    pulls = AzureDevOpsForge().list_open_pulls(ORG, "proj/app", "pat")
    assert len(pulls) == 101
    assert pulls[7] == {
        "number": 7,
        "title": "Update 7",
        "head_ref": "renovate/dep-7",
        "head_sha": f"{7:040x}",
        "created_at": "2026-11-16T08:00:00.1234567Z",
    }
    assert azure_devops._PR_BY_COMMIT[(ORG, "proj/app", f"{7:040x}")] == (7, "pid-1")
    assert [method for method, _ in calls] == ["GET", "GET"]
    assert calls[0][1] == (
        f"{ORG}/proj/_apis/git/repositories/app/pullrequests"
        "?searchCriteria.status=active&$top=100&$skip=0&api-version=7.1"
    )
    assert "$skip=100" in calls[1][1]

    # a repo with more pull requests than the cap stops after MAX_PAGES pages
    calls = _ado(monkeypatch, lambda url: {"value": [entry(1)] * 100})
    assert len(AzureDevOpsForge().list_open_pulls(ORG, "proj/app", "pat")) == 1000
    assert len(calls) == azure_devops.MAX_PAGES


def test_azure_devops_pull_diff_builds_a_unified_diff(monkeypatch):
    base, head = "b" * 40, "c" * 40
    content = {
        ("/a.txt", base): "one\ntwo\n",
        ("/a.txt", head): "one\n2\n",
        ("/new.txt", head): "fresh",
    }

    def answer(url):
        if "/items?" in url:
            path = url.split("path=")[1].split("&")[0]
            sha = url.split("versionDescriptor.version=")[1].split("&")[0]
            assert "versionDescriptor.versionType=commit&includeContent=true" in url
            if (path, sha) not in content:
                raise pr.PullRequestError(f"Azure DevOps returned 404 Not Found for GET {url}")
            return {"content": content[(path, sha)]}
        if "/diffs/commits" in url:
            return {"commonCommit": base}
        if url.endswith("/iterations?api-version=7.1"):
            return {"value": [{"id": 1}]}
        if "/iterations/1/changes" in url:
            return {
                "changeEntries": [{"item": {"path": "/a.txt"}}, {"item": {"path": "/new.txt"}}]
            }
        return {
            "status": "active",
            "lastMergeSourceCommit": {"commitId": head},
            "targetRefName": "refs/heads/main",
            "repository": {"project": {"id": "pid-1"}},
        }

    calls = _ado(monkeypatch, answer)
    forge = AzureDevOpsForge()
    diff = forge.pull_diff(ORG, "proj/app", "pat", 7, 10_000)
    assert diff == (
        "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n one\n-two\n+2\n"
        "diff --git a/new.txt b/new.txt\n--- a/new.txt\n+++ b/new.txt\n@@ -0,0 +1 @@\n+fresh\n"
    )
    assert {method for method, _ in calls} == {"GET"}
    assert [n for n, _ in schedules._file_diffs(diff)] == ["a.txt", "new.txt"]

    # no more files are fetched once max_bytes is reached
    calls.clear()
    assert "new.txt" not in forge.pull_diff(ORG, "proj/app", "pat", 7, 10)
    assert sum("/items?" in url for _, url in calls) == 2


# ---- API -------------------------------------------------------------------


def test_api_input_block_and_gates_human_only(tmp_path, monkeypatch):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("FUBALA_OWNER_BOOTSTRAP", "s3cret")
    app = create_app()
    init_db(app.state.engine)
    set_api_token(app.state.engine, "fubal_legacy")
    block = {"kind": "open_pull_requests", "head_prefix": "renovate/"}
    with TestClient(app) as c:
        agent = {"Authorization": "Bearer fubal_legacy"}
        made = c.post("/api/v1/auth/bootstrap", json={"label": "o", "secret": "s3cret"})
        human = {"Authorization": f"Bearer {made.json()['token']}"}
        pid = _project(app.state.engine)
        body = _body(pid, input_block=block, gate_spec="auto")

        assert c.post("/api/v1/schedules", json=body, headers=agent).status_code == 403
        created = c.post("/api/v1/schedules", json=body, headers=human)
        assert created.status_code == 201
        out = created.json()
        assert (out["input_block"], out["gate_spec"], out["gate_code"]) == (block, "auto", "human")
        sid = out["id"]
        with Session(app.state.engine) as db:
            assert json.loads(db.get(Schedule, sid).input_block) == block

        change = {"gate_code": "auto", "input_block": {**block, "head_prefix": "deps/"}}
        url = f"/api/v1/schedules/{sid}"
        assert c.patch(url, json=change, headers=agent).status_code == 403
        edited = c.patch(url, json=change, headers=human)
        assert edited.status_code == 200
        assert edited.json()["input_block"]["head_prefix"] == "deps/"
        assert (edited.json()["gate_spec"], edited.json()["gate_code"]) == ("auto", "auto")

        # an absent input_block is kept, an explicit null clears it
        kept = c.patch(url, json={"gate_spec": "human"}, headers=human).json()
        assert kept["input_block"]["head_prefix"] == "deps/" and kept["gate_spec"] == "human"
        assert c.patch(url, json={"input_block": None}, headers=human).json()["input_block"] is None

        for bad in (
            {"input_block": {"kind": "open_pull_requests"}},
            {"input_block": {"kind": "open_pull_requests", "head_prefix": ""}},
            {"input_block": {"kind": "open_pull_requests", "head_prefix": "x" * 101}},
            {"input_block": {"kind": "open_pull_requests", "head_prefix": 5}},
            {"input_block": {"kind": "issues", "head_prefix": "renovate/"}},
            {"input_block": {**block, "extra": 1}},
            {"input_block": "renovate/"},
            {"gate_spec": "machine"},
            {"gate_code": ""},
        ):
            posted = c.post("/api/v1/schedules", json=_body(pid, **bad), headers=human)
            assert posted.status_code == 422, bad
            assert c.patch(url, json=bad, headers=human).status_code == 422, bad
