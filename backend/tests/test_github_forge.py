"""GitHubForge: behaviour the contract suite does not cover.

Mutation ledger: close_pull payload {"state":"closed"} -> {"state":"open"} (github.py) is killed by
test_close_pull_sends_state_closed.
"""

from __future__ import annotations

import base64
import inspect
from urllib.parse import parse_qs

import pytest

from app import pr
from app.forge import Forge, ForgeUnsupported
from app.github import GitHubForge
from tests.test_forge_contract import HEAD_SHA, TOKEN, FakeForge, closed_port_origin

REPO = "o/r"


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(pr, "PR_BACKOFF_BASE", 0.0)
    fake = FakeForge()
    yield fake
    fake.httpd.shutdown()
    fake.httpd.server_close()


def _pull(**over) -> dict:
    return {
        "number": 7, "state": "open", "merged": False, "mergeable": True,
        "merge_commit_sha": "b" * 40, "html_url": "https://gh.example/o/r/pull/7",
        "head": {"ref": "story", "sha": HEAD_SHA}, "base": {"ref": "main"}, **over,
    }


def test_get_pull_mergeable_null_is_none(server):
    server.routes = [("GET", r"/pulls/7$", lambda req: (200, _pull(mergeable=None)))]
    got = GitHubForge().get_pull(server.origin, REPO, TOKEN, 7)
    assert got["mergeable"] is None
    assert got["merge_commit_sha"] is None  # the test-merge commit of an unmerged PR
    assert got["base_ref"] == "main" and got["merge_base"] is None


def test_get_pull_merged(server):
    server.routes = [
        ("GET", r"/pulls/7$", lambda req: (200, _pull(state="closed", merged=True)))
    ]
    got = GitHubForge().get_pull(server.origin, REPO, TOKEN, 7)
    assert got["merged"] is True and got["state"] == "closed"
    assert got["merge_commit_sha"] == "b" * 40


def test_request_headers_and_body(server):
    server.routes = [("POST", r"/pulls$", lambda req: (201, _pull()))]
    url, number = GitHubForge().create_pull(server.origin, REPO, TOKEN, "story", "main", "T", "B")
    assert (url, number) == ("https://gh.example/o/r/pull/7", 7)
    req = server.requests[0]
    headers = {k.lower(): v for k, v in req.headers.items()}  # urllib recases names
    assert headers["authorization"] == f"Bearer {TOKEN}"
    assert headers["accept"] == "application/vnd.github+json"
    assert headers["x-github-api-version"] == "2022-11-28"
    assert req.json() == {"title": "T", "body": "B", "head": "story", "base": "main"}


def test_create_pull_already_exists_is_conflict(server):
    body = {"errors": [{"message": "A pull request already exists for o:story."}]}
    server.routes = [("POST", r"/pulls$", lambda req: (422, body))]
    with pytest.raises(pr.PullRequestConflictError):
        GitHubForge().create_pull(server.origin, REPO, TOKEN, "story", "main", "T")
    assert len(server.requests) == 1


def test_create_pull_other_422_is_plain_error(server):
    body = {"errors": [{"message": "No commits between main and story"}]}
    server.routes = [("POST", r"/pulls$", lambda req: (422, body))]
    with pytest.raises(pr.PullRequestError) as exc:
        GitHubForge().create_pull(server.origin, REPO, TOKEN, "story", "main", "T")
    assert not isinstance(exc.value, pr.PullRequestConflictError)
    assert str(exc.value).startswith("GitHub returned 422 ")


def test_find_open_pull_matches_head_ref(server):
    listing = [_pull(number=3, head={"ref": "other", "sha": HEAD_SHA}), _pull()]
    server.routes = [("GET", r"/pulls$", lambda req: (200, listing))]
    assert GitHubForge().find_open_pull(server.origin, REPO, TOKEN, "story") == (
        "https://gh.example/o/r/pull/7", 7,
    )
    query = server.requests[0].query
    assert "head=o%3Astory" in query and "state=open" in query and "per_page=100" in query


def test_public_pr_url():
    forge = GitHubForge()
    kwargs = {"web_base": None, "repo": REPO, "index": 7}
    assert forge.public_pr_url("https://x/y", api_base="https://api.github.com", **kwargs) == (
        "https://x/y"
    )
    assert forge.public_pr_url(None, api_base="https://api.github.com", **kwargs) == (
        "https://github.com/o/r/pull/7"
    )
    assert forge.public_pr_url(None, api_base="https://ghe.example/api/v3", **kwargs) == (
        "https://ghe.example/o/r/pull/7"
    )
    assert forge.public_pr_url(
        None, api_base="https://api.github.com", web_base="https://w.example/", repo=REPO, index=7
    ) == "https://w.example/o/r/pull/7"


@pytest.mark.parametrize(
    ("api_base", "origin"),
    [
        ("https://api.github.com", "https://github.com"),
        ("https://api.github.com/", "https://github.com"),
        ("https://ghe.example/api/v3", "https://ghe.example"),
        ("https://ghe.example", "https://ghe.example"),
    ],
)
def test_push_origin(api_base, origin):
    env = GitHubForge().push_env(api_base, TOKEN)
    assert env["GIT_CONFIG_COUNT"] == "1"
    assert env["GIT_CONFIG_KEY_0"] == f"http.{origin}/.extraheader"
    basic = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert env["GIT_CONFIG_VALUE_0"] == f"Authorization: Basic {basic}"
    assert TOKEN not in "".join(v for k, v in env.items() if k != "GIT_CONFIG_VALUE_0")
    assert TOKEN not in "".join(env)  # no env key names the token


def test_ci_paths_and_patterns():
    forge = GitHubForge()
    assert forge.ci_paths() == (".github/",) and forge.supports_train is False
    story_re, train_re = forge.merge_subject_patterns()
    m = story_re.match("Merge pull request #42 from o/fubala/abc123")
    assert m and m["pr"] == "42" and m["ref"] == "abc123"
    m = story_re.match("Fix the thing (#42)")
    assert m and m["pr"] == "42" and m["title"] == "Fix the thing"
    assert "ref" not in m.re.groupindex
    m = story_re.match("Merge pull request #3 from x (#5)")
    assert m and m["pr"] == "5"
    assert not story_re.match("Merge branch 'main' into fubala/x")
    assert not story_re.match("Merge pull request #42 from o/story")
    assert not train_re.match("Fix the thing (#42)")


def test_errors_and_logs_never_hold_the_token(server, caplog):
    caplog.set_level("DEBUG")
    forge = GitHubForge()
    server.fixed_status = 401
    with pytest.raises(pr.PullRequestError) as exc:
        forge.get_pull(server.origin, REPO, TOKEN, 7)
    assert "GitHub returned 401" in str(exc.value)
    refused = closed_port_origin()
    with pytest.raises(pr.PullRequestError) as exc2:
        forge.get_pull(refused, REPO, TOKEN, 7)
    for text in (str(exc.value), str(exc2.value), caplog.text):
        assert TOKEN not in text
        assert base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode() not in text


def _stub_names() -> list[str]:
    implemented = {
        "create_pull", "find_open_pull", "get_pull", "public_pr_url", "push_env",
        "ci_paths", "merge_subject_patterns",
        "combined_status", "all_statuses", "status_description", "branch_head",
        "compare_merge_base", "required_contexts", "pull_files",
        "merge_pull", "update_branch", "branch_merged", "delete_branch",
        "find_latest_workflow_run", "rerun_workflow_run", "workflow_run",
        "close_pull", "create_pull_comment", "list_open_pulls", "pull_diff",
    }
    protocol = {
        n for n, _ in inspect.getmembers(Forge, inspect.isfunction) if not n.startswith("_")
    }
    return sorted(protocol - implemented)


@pytest.mark.parametrize("op", _stub_names())
def test_stubs_raise_without_a_request(server, op):
    with pytest.raises(ForgeUnsupported, match=f"github: {op} not supported"):
        getattr(GitHubForge(), op)(server.origin, REPO, TOKEN, 7)
    assert server.requests == []


def test_stub_list_is_complete():
    assert len(_stub_names()) == 3
    assert not hasattr(GitHubForge, "__getattr__")


def _serve_checks(server, statuses, runs):
    server.routes = [
        ("GET", r"/statuses$", lambda req: (200, statuses)),
        ("GET", r"/check-runs$", lambda req: (200, {"check_runs": runs})),
    ]


def _run(name="build", status="completed", conclusion="success", **over) -> dict:
    return {"id": 1, "name": name, "status": status, "conclusion": conclusion,
            "started_at": "2026-01-01T00:00:00Z", "html_url": "https://gh.example/r/1", **over}


def _legacy(state, context="ci/legacy", description="legacy desc") -> dict:
    return {"id": 5, "context": context, "state": state, "description": description,
            "target_url": None, "updated_at": "2026-01-01T00:00:00Z"}


def test_green_status_and_queued_run_is_pending(server):
    _serve_checks(server, [_legacy("success")], [_run(status="queued", conclusion=None)])
    assert GitHubForge().combined_status(server.origin, REPO, TOKEN, HEAD_SHA) == "pending"


def test_failed_status_beats_green_run(server):
    _serve_checks(server, [_legacy("failure")], [_run()])
    forge = GitHubForge()
    assert forge.combined_status(server.origin, REPO, TOKEN, HEAD_SHA) == "failure"
    assert forge.status_description(server.origin, REPO, TOKEN, HEAD_SHA) == "legacy desc"


def test_no_statuses_and_no_runs_is_none(server):
    _serve_checks(server, [], [])
    assert GitHubForge().combined_status(server.origin, REPO, TOKEN, HEAD_SHA) is None


def test_all_statuses_one_entry_per_status_and_run(server):
    _serve_checks(server, [_legacy("success")], [_run("a"), _run("b", conclusion="cancelled")])
    got = GitHubForge().all_statuses(server.origin, REPO, TOKEN, HEAD_SHA)
    assert [(e["context"], e["status"]) for e in got] == [
        ("ci/legacy", "success"), ("a", "success"), ("b", "error"),
    ]
    assert set(got[0]) == {"id", "context", "status", "description", "target_url", "updated_at"}


@pytest.mark.parametrize("strict", [True, False])
def test_required_contexts_checks_only_ignores_strict(server, strict):
    body = {"strict": strict, "checks": [{"context": "a"}, {"context": "b"}, {"context": "a"}]}
    server.routes = [("GET", r"/protection/required_status_checks$", lambda req: (200, body))]
    got = GitHubForge().required_contexts(server.origin, REPO, TOKEN, "main")
    assert got == ["a", "b"]


def test_branch_head_and_compare_merge_base(server):
    server.routes = [
        ("GET", r"/branches/main$", lambda req: (200, {"commit": {"sha": "c" * 40}})),
        ("GET", r"/compare/main\.\.\.story$",
         lambda req: (200, {"merge_base_commit": {"sha": "d" * 40}})),
    ]
    forge = GitHubForge()
    assert forge.branch_head(server.origin, REPO, TOKEN, "main") == "c" * 40
    assert forge.compare_merge_base(server.origin, REPO, TOKEN, "main", "story") == "d" * 40
    assert forge.branch_head(server.origin, REPO, TOKEN, "gone") is None
    assert forge.compare_merge_base(server.origin, REPO, TOKEN, "main", "gone") is None


def test_pull_files_reads_two_pages(server):
    def files(req):
        page = int(parse_qs(req.query)["page"][0])
        count = 100 if page == 1 else 3
        return 200, [{"filename": f"f{page}-{i}"} for i in range(count)]

    server.routes = [("GET", r"/pulls/7/files$", files)]
    got = GitHubForge().pull_files(server.origin, REPO, TOKEN, 7)
    assert len(got) == 103
    assert got[0] == "f1-0" and got[-1] == "f2-2"


def test_merge_body_and_methods(server):
    server.routes = [("PUT", r"/pulls/7/merge$", lambda req: (200, {"merged": True}))]
    GitHubForge().merge_pull(server.origin, REPO, TOKEN, 7, HEAD_SHA, force=True)
    GitHubForge("squash").merge_pull(server.origin, REPO, TOKEN, 7, HEAD_SHA)
    assert server.requests[0].json() == {"merge_method": "merge", "sha": HEAD_SHA}
    assert server.requests[1].json()["merge_method"] == "squash"
    with pytest.raises(ValueError):
        GitHubForge("fast-forward")


def test_merge_error_mapping(server):
    forge = GitHubForge()
    server.routes = [("PUT", r"/pulls/7/merge$", lambda req: (405, {"message": "not mergeable"}))]
    with pytest.raises(pr.PullRequestConflictError):
        forge.merge_pull(server.origin, REPO, TOKEN, 7, HEAD_SHA)
    server.routes = [("PUT", r"/pulls/7/merge$", lambda req: (409, {"message": "Head changed"}))]
    with pytest.raises(pr.TransientPullRequestError) as exc:
        forge.merge_pull(server.origin, REPO, TOKEN, 7, HEAD_SHA)
    assert str(exc.value).startswith("GitHub returned 409")
    server.routes = [("PUT", r"/pulls/7/merge$", lambda req: (405, {"message": "already merged"}))]
    forge.merge_pull(server.origin, REPO, TOKEN, 7, HEAD_SHA)


def test_update_branch_422s(server):
    forge = GitHubForge()
    server.routes = [
        ("PUT", r"/update-branch$", lambda req: (422, {"message": "Branch is up to date"}))
    ]
    with pytest.raises(pr.PullRequestUpToDateError):
        forge.update_branch(server.origin, REPO, TOKEN, 7)
    server.routes = [("PUT", r"/update-branch$", lambda req: (422, {"message": "merge conflict"}))]
    with pytest.raises(pr.PullRequestError) as exc:
        forge.update_branch(server.origin, REPO, TOKEN, 7)
    assert not isinstance(exc.value, pr.PullRequestUpToDateError)
    assert server.requests[-1].json() == {}


def test_branch_merged_paths(server):
    forge = GitHubForge()
    server.routes = [
        ("GET", r"/pulls/7$", lambda req: (200, _pull(state="closed", merged=True))),
    ]
    assert forge.branch_merged(server.origin, REPO, TOKEN, "story", "main", pr_index=7) == (
        True, "b" * 40,
    )
    assert [r.path for r in server.requests] == ["/repos/o/r/pulls/7"]
    server.routes = [("GET", r"/compare/main\.\.\.story$", lambda req: (200, {"ahead_by": 0}))]
    assert forge.branch_merged(server.origin, REPO, TOKEN, "story", "main") == (True, None)
    server.routes = [("GET", r"/compare/main\.\.\.story$", lambda req: (200, {"ahead_by": 2}))]
    assert forge.branch_merged(server.origin, REPO, TOKEN, "story", "main") == (False, None)
    server.fixed_status = 500
    with pytest.raises(pr.PullRequestError):
        forge.branch_merged(server.origin, REPO, TOKEN, "story", "main")


def test_delete_branch_missing_ref_is_success(server):
    server.routes = [
        ("DELETE", r"/git/refs/heads/story$",
         lambda req: (422, {"message": "Reference does not exist"})),
    ]
    GitHubForge().delete_branch(server.origin, REPO, TOKEN, "story")
    server.routes = [("DELETE", r"/git/refs/heads/story$", lambda req: (422, {"message": "x"}))]
    with pytest.raises(pr.PullRequestError):
        GitHubForge().delete_branch(server.origin, REPO, TOKEN, "story")


def test_workflow_run_lookup_and_rerun(server):
    runs = {"workflow_runs": [
        {"id": 4, "head_sha": HEAD_SHA}, {"id": 9, "head_sha": "f" * 40},
        {"id": 6, "head_sha": HEAD_SHA},
    ]}
    server.routes = [
        ("GET", r"/actions/runs$", lambda req: (200, runs)),
        ("POST", r"/actions/runs/6/rerun-failed-jobs$", lambda req: (201, {})),
    ]
    forge = GitHubForge()
    assert forge.find_latest_workflow_run(server.origin, REPO, TOKEN, HEAD_SHA) == 6
    assert f"head_sha={HEAD_SHA}" in server.requests[0].query
    forge.rerun_workflow_run(server.origin, REPO, TOKEN, 6)
    assert (server.requests[1].method, server.requests[1].path) == (
        "POST", "/repos/o/r/actions/runs/6/rerun-failed-jobs",
    )


def test_new_calls_never_hold_the_token(server, caplog):
    caplog.set_level("DEBUG")
    server.fixed_status = 403
    forge = GitHubForge()
    with pytest.raises(pr.PullRequestError) as exc:
        forge.merge_pull(server.origin, REPO, TOKEN, 7, HEAD_SHA)
    with pytest.raises(pr.PullRequestError) as exc2:
        forge.rerun_workflow_run(server.origin, REPO, TOKEN, 6)
    for text in (str(exc.value), str(exc2.value), caplog.text):
        assert TOKEN not in text


def test_list_open_pulls_pages_and_maps_keys(server):
    def page(req):
        n = int(parse_qs(req.query)["page"][0])
        count = 100 if n == 1 else 1
        return 200, [
            {
                "number": n * 1000 + i, "title": "T", "created_at": "2026-01-01T00:00:00Z",
                "head": {"ref": "story", "sha": HEAD_SHA},
            }
            for i in range(count)
        ]

    server.routes = [("GET", r"/pulls$", page)]
    got = GitHubForge().list_open_pulls(server.origin, REPO, TOKEN)
    assert len(got) == 101 and len(server.requests) == 2
    assert got[0] == {
        "number": 1000, "title": "T", "head_ref": "story", "head_sha": HEAD_SHA,
        "created_at": "2026-01-01T00:00:00Z",
    }


def test_pull_diff_sends_diff_accept_and_truncates(server):
    server.routes = [("GET", r"/pulls/7$", lambda req: (200, "x" * 50))]
    got = GitHubForge().pull_diff(server.origin, REPO, TOKEN, 7, 10)
    assert len(got) == 10
    headers = {k.lower(): v for k, v in server.requests[0].headers.items()}
    assert headers["accept"] == "application/vnd.github.diff"
    assert headers["authorization"] == f"Bearer {TOKEN}"


def test_close_pull_sends_state_closed(server):
    server.routes = [("PATCH", r"/pulls/7$", lambda req: (200, _pull(state="closed")))]
    GitHubForge().close_pull(server.origin, REPO, TOKEN, 7)
    assert server.requests[0].json() == {"state": "closed"}


def test_close_pull_422_is_a_plain_error(server):
    server.routes = [("PATCH", r"/pulls/7$", lambda req: (422, {"message": "merged"}))]
    with pytest.raises(pr.PullRequestError) as exc:
        GitHubForge().close_pull(server.origin, REPO, TOKEN, 7)
    assert not isinstance(exc.value, pr.PullRequestConflictError)


def test_pull_diff_error_leaks_no_token(server, caplog):
    server.routes = [("GET", r"/pulls/7$", lambda req: (406, {"message": "too large"}))]
    with pytest.raises(pr.PullRequestError) as exc:
        GitHubForge().pull_diff(server.origin, REPO, TOKEN, 7, 100)
    refused = closed_port_origin()
    with pytest.raises(pr.PullRequestError) as exc2:
        GitHubForge().pull_diff(refused, REPO, TOKEN, 7, 100)
    for text in (str(exc.value), str(exc2.value), caplog.text):
        assert TOKEN not in text
