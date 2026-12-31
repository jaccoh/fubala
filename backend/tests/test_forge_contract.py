"""Forge adapter contract: every adapter meets the same behaviour against a
local fake HTTP server (nothing is mocked at function level; the requests
reach a real socket).

To add an adapter: add one ForgeCase plus its routes (a `<name>_routes(state)`
function and one entry in CASES).

The fakes reproduce only what the adapters request; behaviour against a live
forge is not proved here.
"""

from __future__ import annotations

import base64
import json
import re
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from app import azure_devops, pr
from app.forge import ForgeUnsupported, forge_for, touches_ci_paths
from app.github import GitHubForge

TOKEN = "tok-SENTINEL-4f9a1c"
LEAKS = (
    TOKEN,
    base64.b64encode(f":{TOKEN}".encode()).decode(),
    base64.b64encode(TOKEN.encode()).decode(),
    base64.b64encode(f"x-token-auth:{TOKEN}".encode()).decode(),
    base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode(),
)
HEAD_SHA = "a" * 40
VERDICTS = ("success", "pending", "failure", None)


@dataclass
class Req:
    method: str
    path: str
    query: str
    headers: dict[str, str]
    body: str

    def json(self):
        return json.loads(self.body)


# a route answers (status, payload) or (status, payload, extra response headers)
Route = tuple[str, str, Callable[[Req], tuple]]


class FakeForge:
    def __init__(self) -> None:
        self.routes: list[Route] = []
        self.requests: list[Req] = []
        self.fixed_status: int | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode() if length else ""
                parts = urlsplit(self.path)
                req = Req(self.command, parts.path, parts.query, dict(self.headers), body)
                outer.requests.append(req)
                status, payload, extra = 404, {"message": "not found"}, {}
                if outer.fixed_status is not None:
                    status, payload = outer.fixed_status, {"message": "fixed error"}
                else:
                    for method, pattern, fn in outer.routes:
                        if method == req.method and re.search(pattern, req.path):
                            status, payload, *rest = fn(req)
                            extra = rest[0] if rest else {}
                            break
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in extra.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _serve

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()

    def mutations(self) -> list[Req]:
        return [r for r in self.requests if r.method != "GET"]


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(pr, "PR_BACKOFF_BASE", 0.0)
    azure_devops._PR_BY_COMMIT.clear()
    fake = FakeForge()
    yield fake
    fake.httpd.shutdown()
    fake.httpd.server_close()
    azure_devops._PR_BY_COMMIT.clear()


def closed_port_origin() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


# ---- Gitea fake -----------------------------------------------------------


def gitea_routes(state: dict) -> list[Route]:
    base = r"^/api/v1/repos/o/r"

    def create(req: Req):
        state["prs"].append(req.json()["head"])
        return 201, {"number": 7, "html_url": "https://git.example/o/r/pulls/7"}

    def listing(req: Req):
        return 200, [
            {"number": 7, "html_url": "https://git.example/o/r/pulls/7", "head": {"ref": h}}
            for h in state["prs"]
        ]

    def one(req: Req):
        return 200, {
            "state": "open", "merged": False, "mergeable": True,
            "head": {"sha": HEAD_SHA}, "base": {"ref": "main"},
        }

    def status(req: Req):
        native = state["native"]
        return 200, {"state": native} if native else {}

    def ok(req: Req):
        return 200, {}

    def delete(req: Req):
        branch = req.path.rsplit("/branches/", 1)[1]
        if branch not in state["branches"]:
            return 404, {"message": "not found"}
        state["branches"].discard(branch)
        return 204, {}

    def protection(req: Req):
        if not state["protected"]:
            return 404, {"message": "not found"}
        return 200, {"enable_status_check": True, "status_check_contexts": ["ci/build"]}

    return [
        ("DELETE", base + r"/branches/.+$", delete),
        ("GET", base + r"/branch_protections/main$", protection),
        ("POST", base + r"/pulls$", create),
        ("GET", base + r"/pulls$", listing),
        ("GET", base + r"/pulls/7$", one),
        ("GET", base + rf"/commits/{HEAD_SHA}/status$", status),
        ("POST", base + r"/pulls/7/merge$", ok),
        ("POST", base + r"/pulls/7/update$", ok),
        ("PATCH", base + r"/pulls/7$", ok),
        ("POST", base + r"/issues/7/comments$", ok),
    ]


# ---- Azure DevOps fake ----------------------------------------------------


def azure_devops_routes(state: dict) -> list[Route]:
    base = r"^/org/proj/_apis/git/repositories/repo/pullrequests"

    def entry(head: str) -> dict:
        return {
            "pullRequestId": 7, "status": "active", "mergeStatus": "succeeded",
            "sourceRefName": f"refs/heads/{head}", "targetRefName": "refs/heads/main",
            "lastMergeSourceCommit": {"commitId": HEAD_SHA},
            "repository": {"project": {"id": "proj-id"}},
            "_links": {"web": {"href": "https://dev.example/org/proj/_git/repo/pullrequest/7"}},
        }

    def create(req: Req):
        head = req.json()["sourceRefName"].removeprefix("refs/heads/")
        state["prs"].append(head)
        return 201, entry(head)

    def listing(req: Req):
        # ADO filters on the server: searchCriteria.sourceRefName
        wanted = parse_qs(req.query).get("searchCriteria.sourceRefName")
        heads = [h for h in state["prs"] if not wanted or f"refs/heads/{h}" == wanted[0]]
        return 200, {"value": [entry(h) for h in heads]}

    def one(req: Req):
        return 200, entry(state["prs"][0] if state["prs"] else "story")

    def statuses(req: Req):
        native = state["native"]
        value = [{"id": 1, "state": native, "context": {"genre": "ci", "name": "build"}}]
        return 200, {"value": value if native else []}

    def ok(req: Req):
        return 200, {}

    repo_path = r"^/org/proj/_apis/git/repositories/repo"

    def refs(req: Req):
        wanted = parse_qs(req.query).get("filter", [""])[0]
        return 200, {
            "value": [
                {"name": f"refs/heads/{b}", "objectId": HEAD_SHA}
                for b in state["branches"]
                if f"heads/{b}".startswith(wanted)
            ]
        }

    def update_refs(req: Req):
        results = []
        for item in req.json():
            branch = item["name"].removeprefix("refs/heads/")
            state["branches"].discard(branch)
            results.append({"name": item["name"], "success": True, "updateStatus": "succeeded"})
        return 200, {"value": results}

    def policies(req: Req):
        if not state["protected"]:
            return 200, {"value": []}
        policy = {
            "isEnabled": True, "isBlocking": True,
            "type": {"id": azure_devops._STATUS_POLICY, "displayName": "Status"},
            "settings": {
                "statusGenre": "ci", "statusName": "build",
                "scope": [{"repositoryId": "repo-id", "refName": "refs/heads/main",
                           "matchKind": "Exact"}],
            },
        }
        return 200, {"value": [policy]}

    return [
        ("GET", repo_path + r"/refs$", refs),
        ("POST", repo_path + r"/refs$", update_refs),
        ("GET", repo_path + r"$", lambda req: (200, {"id": "repo-id"})),
        ("GET", r"^/org/proj/_apis/policy/configurations$", policies),
        ("POST", base + r"$", create),
        ("GET", base + r"$", listing),
        ("GET", base + r"/7$", one),
        ("PATCH", base + r"/7$", ok),
        ("GET", base + r"/7/statuses$", statuses),
        ("GET", r"^/org/proj/_apis/policy/evaluations$", lambda req: (200, {"value": []})),
        ("POST", base + r"/7/threads$", ok),
    ]


# ---- Bitbucket Cloud fake -------------------------------------------------

BB_SHORT = HEAD_SHA[:12]


def bitbucket_routes(state: dict) -> list[Route]:
    base = r"^/2\.0/repositories/ws/slug"

    def entry(head: str) -> dict:
        return {
            "id": 7, "state": "OPEN",
            "source": {"branch": {"name": head}, "commit": {"hash": BB_SHORT}},
            "destination": {"branch": {"name": "main"}},
            "links": {"html": {"href": "https://bitbucket.example/ws/slug/pull-requests/7"}},
        }

    def create(req: Req):
        head = req.json()["source"]["branch"]["name"]
        state["prs"].append(head)
        return 201, entry(head)

    def listing(req: Req):
        return 200, {"values": [entry(h) for h in state["prs"]]}

    def one(req: Req):
        return 200, entry(state["prs"][0] if state["prs"] else "story")

    def commit(req: Req):
        return 200, {"hash": HEAD_SHA}

    def statuses(req: Req):
        native = state["native"]
        return 200, {"values": [{"key": "ci", "state": native, "updated_on": "2026-01-01"}]
                     if native else []}

    def merge(req: Req):
        state["bb_polls"] = 0
        return 202, {"type": "pullrequest_merge_task"}, {
            "Location": state["origin"]
            + "/2.0/repositories/ws/slug/pullrequests/7/merge/task-status/t1"
        }

    def task(req: Req):
        state["bb_polls"] += 1
        return 200, {"task_status": "PENDING" if state["bb_polls"] < 2 else "SUCCESS"}

    def delete(req: Req):
        branch = req.path.rsplit("/refs/branches/", 1)[1]
        if branch not in state["branches"]:
            return 404, {"type": "error"}
        state["branches"].discard(branch)
        return 204, {}

    def decline(req: Req):
        return 200, {"id": 7, "state": "DECLINED"}

    def comment(req: Req):
        return 201, {"id": 1}

    return [
        ("POST", base + r"/pullrequests/7/decline$", decline),
        ("POST", base + r"/pullrequests/7/comments$", comment),
        ("POST", base + r"/pullrequests/7/merge$", merge),
        ("GET", base + r"/pullrequests/7/merge/task-status/t1$", task),
        ("DELETE", base + r"/refs/branches/.+$", delete),
        ("GET", base + rf"/commit/{HEAD_SHA}/statuses$", statuses),
        ("POST", base + r"/pullrequests$", create),
        ("GET", base + r"/pullrequests$", listing),
        ("GET", base + r"/pullrequests/7$", one),
        ("GET", base + rf"/commit/{BB_SHORT}$", commit),
    ]


# ---- GitHub fake ----------------------------------------------------------


def github_routes(state: dict) -> list[Route]:
    base = r"^/api/v3/repos/o/r/pulls"

    def entry(head: str) -> dict:
        return {
            "number": 7, "state": "open", "merged": False, "mergeable": True,
            "html_url": "https://github.example/o/r/pull/7", "merge_commit_sha": None,
            "head": {"ref": head, "sha": HEAD_SHA}, "base": {"ref": "main"},
        }

    def create(req: Req):
        state["prs"].append(req.json()["head"])
        return 201, entry(req.json()["head"])

    def listing(req: Req):
        # GitHub filters on the server: head=<owner>:<branch>
        wanted = parse_qs(req.query).get("head")
        heads = [h for h in state["prs"] if not wanted or f"o:{h}" == wanted[0]]
        return 200, [entry(h) for h in heads]

    def one(req: Req):
        return 200, entry(state["prs"][0] if state["prs"] else "story")

    def check_runs(req: Req):
        native = state["native"]
        if not native:
            return 200, {"total_count": 0, "check_runs": []}
        done = native not in ("queued", "in_progress")
        run = {
            "id": 1, "name": "ci/build", "status": "completed" if done else native,
            "conclusion": native if done else None, "started_at": "2026-01-01T00:00:00Z",
            "html_url": "https://github.example/o/r/runs/1",
        }
        return 200, {"total_count": 1, "check_runs": [run]}

    def protection(req: Req):
        if not state["protected"]:
            return 404, {"message": "Not Found"}
        return 200, {
            "strict": True, "contexts": ["ci/build"], "checks": [{"context": "ci/build"}],
        }

    def delete_ref(req: Req):
        branch = req.path.rsplit("/git/refs/heads/", 1)[1]
        if branch not in state["branches"]:
            return 404, {"message": "Not Found"}
        state["branches"].discard(branch)
        return 204, {}

    root = r"^/api/v3/repos/o/r"
    return [
        ("PUT", base + r"/7/merge$", lambda req: (200, {"merged": True})),
        ("PUT", base + r"/7/update-branch$", lambda req: (202, {"message": "Updating"})),
        ("DELETE", root + r"/git/refs/heads/story-branch$", delete_ref),
        ("GET", root + rf"/commits/{HEAD_SHA}/statuses$", lambda req: (200, [])),
        ("GET", root + rf"/commits/{HEAD_SHA}/check-runs$", check_runs),
        ("GET", root + r"/branches/main/protection/required_status_checks$", protection),
        ("POST", base + r"$", create),
        ("GET", base + r"$", listing),
        ("GET", base + r"/7$", one),
        ("PATCH", base + r"/7$", lambda req: (200, entry("story"))),
        ("POST", root + r"/issues/7/comments$", lambda req: (201, {"id": 1})),
    ]


@dataclass
class ForgeCase:
    name: str
    base_path: str  # appended to the fake server origin
    repo: str
    routes: Callable[[dict], list[Route]]
    native_states: dict  # shared verdict -> the forge's own state (None: no checks)
    merge_method: str  # method of the one request merge_pull mutates with
    update_branch_method: str | None  # None: ForgeUnsupported, no request
    close_method: str
    comment_path: str
    ci_sample: str
    story_subject: str
    train_subject: str | None  # None: the forge has no merge train
    push_env_none: bool
    supports_train: bool
    failed_logs_unsupported: bool
    delete_method: str  # the one request delete_branch mutates with
    delete_path: str
    mergeable: bool | None = True
    subject_title: str | None = "My story"  # None: no title assertion
    push_key_host: str = "https://dev.example/org"
    push_api_base: str | None = None  # push_env argument; default: push_key_host
    factory: Callable[[], object] | None = None  # build the forge without forge_for
    # ops that must raise ForgeUnsupported (and, but for combined_status, send nothing)
    unsupported: frozenset[str] = frozenset()
    pending: dict[str, str] = field(default_factory=dict)  # contract test -> owning story
    forge: object = field(init=False)

    def __post_init__(self) -> None:
        self.forge = (
            self.factory() if self.factory else forge_for(SimpleNamespace(forge=self.name))
        )

    def base_url(self, server: FakeForge) -> str:
        return server.origin + self.base_path


CASES = [
    ForgeCase(
        name="gitea", base_path="", repo="o/r", routes=gitea_routes,
        native_states={
            "success": "success", "pending": "pending", "failure": "failure", None: None,
        },
        merge_method="POST", update_branch_method="POST", close_method="PATCH",
        comment_path="/api/v1/repos/o/r/issues/7/comments",
        ci_sample=".gitea/workflows/ci.yml",
        story_subject="Merge pull request 'My story' (#12) from fubala/abc123 into main",
        train_subject="Merge pull request 'My story' (#12) from train/xyz into main",
        push_env_none=True,
        supports_train=True, failed_logs_unsupported=False,
        delete_method="DELETE", delete_path="/api/v1/repos/o/r/branches/story-branch",
    ),
    ForgeCase(
        name="azure_devops", base_path="/org", repo="proj/repo", routes=azure_devops_routes,
        native_states={
            "success": "succeeded", "pending": "pending", "failure": "failed", None: None,
        },
        merge_method="PATCH", update_branch_method=None, close_method="PATCH",
        comment_path="/org/proj/_apis/git/repositories/repo/pullrequests/7/threads",
        ci_sample=".azure-pipelines/ci.yml",
        story_subject="Merged PR 12: My story",
        train_subject=None,
        push_env_none=False,
        supports_train=False, failed_logs_unsupported=True,
        delete_method="POST", delete_path="/org/proj/_apis/git/repositories/repo/refs",
    ),
    ForgeCase(
        name="bitbucket", base_path="", repo="ws/slug", routes=bitbucket_routes,
        native_states={
            "success": "SUCCESSFUL", "pending": "INPROGRESS", "failure": "FAILED", None: None,
        },
        merge_method="POST", update_branch_method=None, close_method="POST",
        comment_path="/2.0/repositories/ws/slug/pullrequests/7/comments",
        ci_sample="bitbucket-pipelines.yml",
        story_subject="Merged in fubala/abc123 (pull request #12)",
        train_subject=None,
        push_env_none=False,
        supports_train=False, failed_logs_unsupported=True,
        delete_method="DELETE", delete_path="/2.0/repositories/ws/slug/refs/branches/story-branch",
        mergeable=None, subject_title=None, push_key_host="https://bitbucket.org",
        pending={
            "test_required_contexts": "unassigned",
        },
    ),
    ForgeCase(
        name="github", base_path="/api/v3", repo="o/r", routes=github_routes,
        native_states={
            "success": "success", "pending": "queued", "failure": "failure", None: None,
        },
        merge_method="PUT", update_branch_method="PUT", close_method="PATCH",
        comment_path="/api/v3/repos/o/r/issues/7/comments",
        ci_sample=".github/workflows/ci.yml",
        story_subject="My story (#12)",
        train_subject=None,
        push_env_none=False,
        supports_train=False, failed_logs_unsupported=True,
        delete_method="DELETE", delete_path="/api/v3/repos/o/r/git/refs/heads/story-branch",
        push_key_host="https://github.com", push_api_base="https://api.github.com",
        factory=GitHubForge,
    ),
]


@pytest.fixture(params=CASES, ids=lambda c: c.name)
def case(request):
    return request.param


@pytest.fixture(autouse=True)
def _skip_pending(request):
    case = request.node.callspec.params.get("case") if hasattr(request.node, "callspec") else None
    owner = case.pending.get(request.node.originalname) if case else None
    if owner:
        pytest.skip(f"pending story {owner}")


@pytest.fixture
def armed(case, server):
    """(case, server, state, base_url) with the case's routes installed."""
    state = {
        "prs": [], "native": None, "branches": {"story-branch"}, "protected": False,
        "origin": server.origin,
    }
    server.routes = case.routes(state)
    return case, server, state, case.base_url(server)


def _open_pr(armed) -> int:
    case, _, _, base = armed
    _, index = case.forge.create_pull(base, case.repo, TOKEN, "story-branch", "main", "T", "B")
    return index


# ---- contract -------------------------------------------------------------


def test_create_find_get_pull(armed):
    case, server, _, base = armed
    url, index = case.forge.create_pull(base, case.repo, TOKEN, "story-branch", "main", "T", "B")
    assert isinstance(url, str) and url
    assert index == 7
    assert case.forge.find_open_pull(base, case.repo, TOKEN, "story-branch") == (url, 7)
    assert case.forge.find_open_pull(base, case.repo, TOKEN, "other-branch") is None
    got = case.forge.get_pull(base, case.repo, TOKEN, 7)
    assert isinstance(got, dict)
    assert got["state"] == "open"
    assert got["head_sha"] == HEAD_SHA
    assert got["mergeable"] is case.mergeable


@pytest.mark.parametrize("verdict", VERDICTS)
def test_combined_status_uses_shared_vocabulary(armed, verdict):
    case, _, state, base = armed
    if "combined_status" in case.unsupported:
        with pytest.raises(ForgeUnsupported):
            case.forge.combined_status(base, case.repo, TOKEN, HEAD_SHA)
        return
    state["native"] = case.native_states[verdict]
    _open_pr(armed)
    case.forge.get_pull(base, case.repo, TOKEN, 7)  # ADO learns the PR of the sha here
    got = case.forge.combined_status(base, case.repo, TOKEN, HEAD_SHA)
    assert got == verdict
    assert got in ("success", "pending", "failure", None)


def test_merge_pull_sends_one_merge_request_with_head_sha(armed):
    case, server, _, base = armed
    if "merge_pull" in case.unsupported:
        with pytest.raises(ForgeUnsupported):
            case.forge.merge_pull(base, case.repo, TOKEN, 7, HEAD_SHA)
        assert server.requests == []
        return
    case.forge.merge_pull(base, case.repo, TOKEN, 7, HEAD_SHA)
    merges = server.mutations()
    assert len(merges) == 1
    assert merges[0].method == case.merge_method
    assert HEAD_SHA in merges[0].body


def test_update_branch(armed):
    case, server, _, base = armed
    if case.update_branch_method is None or "update_branch" in case.unsupported:
        with pytest.raises(ForgeUnsupported):
            case.forge.update_branch(base, case.repo, TOKEN, 7)
        assert server.requests == []
    else:
        case.forge.update_branch(base, case.repo, TOKEN, 7)
        assert [r.method for r in server.requests] == [case.update_branch_method]


def test_close_pull_sends_one_request(armed):
    case, server, _, base = armed
    if "close_pull" in case.unsupported:
        with pytest.raises(ForgeUnsupported):
            case.forge.close_pull(base, case.repo, TOKEN, 7)
        assert server.requests == []
        return
    case.forge.close_pull(base, case.repo, TOKEN, 7)
    assert [r.method for r in server.requests] == [case.close_method]


def test_create_pull_comment_sends_one_request(armed):
    case, server, _, base = armed
    if "create_pull_comment" in case.unsupported:
        with pytest.raises(ForgeUnsupported):
            case.forge.create_pull_comment(base, case.repo, TOKEN, 7, "hello")
        assert server.requests == []
        return
    case.forge.create_pull_comment(base, case.repo, TOKEN, 7, "hello")
    assert [(r.method, r.path) for r in server.requests] == [("POST", case.comment_path)]
    assert "hello" in server.requests[0].body


def test_push_env(case):
    org_url = case.push_key_host
    api_url = case.push_api_base or (
        "https://api.bitbucket.org" if case.name == "bitbucket" else org_url
    )
    env = case.forge.push_env(api_url, TOKEN)
    if case.push_env_none:
        assert env is None
        return
    # the PAT is in this value by design, so it is left out of the leak checks
    assert isinstance(env, dict) and env
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert all(k.startswith("GIT_CONFIG_") for k in env)
    assert org_url in env["GIT_CONFIG_KEY_0"]


def test_ci_paths(case):
    paths = case.forge.ci_paths()
    assert isinstance(paths, tuple) and paths
    assert touches_ci_paths(["README.md", case.ci_sample], paths)
    assert not touches_ci_paths(["README.md", "src/app.py"], paths)


def test_merge_subject_patterns(case):
    story_re, train_re = case.forge.merge_subject_patterns()
    m = story_re.match(case.story_subject)
    assert m and m["pr"] == "12"
    if case.subject_title is not None:
        assert m["title"] == case.subject_title
    if case.train_subject is None:
        assert not train_re.match(case.story_subject)
        return
    m = train_re.match(case.train_subject)
    assert m and m["title"] == "My story" and m["pr"] == "12"
    assert not story_re.match(case.train_subject)


def test_supports_train(case):
    assert case.forge.supports_train is case.supports_train


def test_failed_job_logs_with_run(armed):
    case, server, _, base = armed
    if not case.failed_logs_unsupported:
        pytest.skip("covered in test_pr")
    with pytest.raises(ForgeUnsupported):
        case.forge.failed_job_logs_with_run(base, case.repo, TOKEN, HEAD_SHA)
    assert server.requests == []


def test_delete_branch(armed):
    case, server, state, base = armed
    case.forge.delete_branch(base, case.repo, TOKEN, "story-branch")
    mutations = server.mutations()
    assert [(r.method, r.path) for r in mutations] == [(case.delete_method, case.delete_path)]
    assert "story-branch" not in state["branches"]
    case.forge.delete_branch(base, case.repo, TOKEN, "story-branch")  # already gone
    assert len(server.mutations()) == (1 if case.name == "azure_devops" else 2)


def test_required_contexts(armed):
    case, _, state, base = armed
    assert case.forge.required_contexts(base, case.repo, TOKEN, "main") is None
    state["protected"] = True
    assert case.forge.required_contexts(base, case.repo, TOKEN, "main") == ["ci/build"]


# ---- token hygiene --------------------------------------------------------


def _assert_clean(text: str) -> None:
    for leak in LEAKS:
        assert leak not in text


@pytest.mark.parametrize("status", [404, 500])
def test_http_errors_do_not_leak_the_token(armed, caplog, status):
    case, server, _, base = armed
    caplog.set_level("DEBUG")
    server.fixed_status = status
    for op in (
        lambda: case.forge.create_pull(base, case.repo, TOKEN, "b", "main", "T"),
        lambda: case.forge.get_pull(base, case.repo, TOKEN, 7),
    ):
        with pytest.raises(pr.PullRequestError) as exc:
            op()
        _assert_clean(str(exc.value))
    assert server.requests
    _assert_clean(caplog.text)


def test_refused_connection_does_not_leak_the_token(case, server, caplog):
    caplog.set_level("DEBUG")
    base = closed_port_origin() + case.base_path
    for op in (
        lambda: case.forge.create_pull(base, case.repo, TOKEN, "b", "main", "T"),
        lambda: case.forge.get_pull(base, case.repo, TOKEN, 7),
    ):
        with pytest.raises(pr.PullRequestError) as exc:
            op()
        _assert_clean(str(exc.value))
    _assert_clean(caplog.text)


# ---- workflow run lookup ---------------------------------------------------

RUN_LOOKUPS = [
    pytest.param(pr.workflow_run, "/api/v1/repos/o/r/actions/runs/7507", id="gitea"),
    pytest.param(GitHubForge().workflow_run, "/repos/o/r/actions/runs/7507", id="github"),
]


@pytest.mark.parametrize("lookup, path", RUN_LOOKUPS)
def test_workflow_run_url_404_and_500(server, lookup, path):
    server.routes = [("GET", f"^{path}$", lambda req: (200, {"head_sha": HEAD_SHA}))]
    assert lookup(server.origin, "o/r", TOKEN, 7507)["head_sha"] == HEAD_SHA
    assert [r.path for r in server.requests] == [path]
    server.fixed_status = 404
    assert lookup(server.origin, "o/r", TOKEN, 7507) is None
    server.fixed_status = 500
    with pytest.raises(pr.PullRequestError):
        lookup(server.origin, "o/r", TOKEN, 7507)


@pytest.mark.parametrize(
    "lookup, payload, started_at",
    [
        (pr.workflow_run, {"started_at": "s"}, "s"),
        (GitHubForge().workflow_run, {"run_started_at": "r", "created_at": "c"}, "r"),
        (GitHubForge().workflow_run, {"created_at": "c"}, "c"),
    ],
)
def test_workflow_run_start_time(server, lookup, payload, started_at):
    server.routes = [("GET", "/actions/runs/7507$", lambda req: (200, payload))]
    assert lookup(server.origin, "o/r", TOKEN, 7507)["started_at"] == started_at


@pytest.mark.parametrize("lookup, path", RUN_LOOKUPS)
def test_workflow_run_status(server, lookup, path):
    server.routes = [("GET", f"^{path}$", lambda req: (200, {"status": "in_progress"}))]
    assert lookup(server.origin, "o/r", TOKEN, 7507)["status"] == "in_progress"


def test_workflow_run_pull_number_from_the_path(server):
    payload = {"path": "test.yaml@refs/pull/1350/head"}
    server.routes = [("GET", "/actions/runs/7507$", lambda req: (200, payload))]
    assert pr.workflow_run(server.origin, "o/r", TOKEN, 7507)["pull"] == 1350
