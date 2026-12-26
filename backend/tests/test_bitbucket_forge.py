"""Bitbucket adapter: auth headers, short-hash resolution and the land poller
reading mergeable None as unknown, never as a conflict."""

import base64
import json

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app import bitbucket, pr, runner
from app import forge as forge_mod
from app.bitbucket import BitbucketForge, _pull_info
from app.models import Project, ProjectDelivery, Story, StoryStatus

SHA = "a" * 40
OPEN = {
    "id": 7,
    "state": "OPEN",
    "source": {"branch": {"name": "fubala/x"}, "commit": {"hash": SHA}},
    "destination": {"branch": {"name": "main"}},
}


def _capture(monkeypatch, replies):
    seen = []

    def fake_call(url, token, method, payload, timeout):
        seen.append((url, token, method))
        return replies(url)

    monkeypatch.setattr(bitbucket, "_call", fake_call)
    return seen


def test_rest_auth_bearer_for_access_token_basic_for_user_token():
    assert bitbucket._rest_auth("abc") == "Bearer abc"
    expected = "Basic " + base64.b64encode(b"me:tok").decode()
    assert bitbucket._rest_auth("me:tok") == expected


def test_push_auth_forms():
    assert bitbucket._push_auth("abc") == "Basic " + base64.b64encode(b"x-token-auth:abc").decode()
    assert bitbucket._push_auth("me:tok") == "Basic " + base64.b64encode(b"me:tok").decode()


def test_push_env_key_follows_api_host():
    f = BitbucketForge()
    assert f.push_env("https://api.bitbucket.org", "t")["GIT_CONFIG_KEY_0"] == (
        "http.https://bitbucket.org.extraHeader"
    )
    assert f.push_env("https://bb.example/", "t")["GIT_CONFIG_KEY_0"] == (
        "http.https://bb.example.extraHeader"
    )


def test_short_head_hash_is_resolved_through_commit_route(monkeypatch):
    short = dict(OPEN, source={"branch": {"name": "b"}, "commit": {"hash": SHA[:12]}})
    seen = _capture(
        monkeypatch, lambda url: {"hash": SHA} if "/commit/" in url else short
    )
    got = BitbucketForge().get_pull("https://api.bitbucket.org", "ws/slug", "t", 7)
    assert got["head_sha"] == SHA
    assert seen[1][0].endswith(f"/2.0/repositories/ws/slug/commit/{SHA[:12]}")


def test_full_head_hash_needs_no_commit_call(monkeypatch):
    seen = _capture(monkeypatch, lambda url: OPEN)
    got = BitbucketForge().get_pull("https://api.bitbucket.org", "ws/slug", "t", 7)
    assert got["head_sha"] == SHA and len(seen) == 1


def test_pull_info_states():
    assert _pull_info(OPEN, SHA)["state"] == "open"
    merged = dict(OPEN, state="MERGED", merge_commit={"hash": "m" * 40})
    info = _pull_info(merged, SHA)
    assert info["merged"] is True and info["state"] == "closed"
    assert info["merge_commit_sha"] == "m" * 40 and info["mergeable"] is None
    assert _pull_info(dict(OPEN, state="DECLINED"), SHA)["merged"] is False


def test_public_pr_url_fallback():
    f = BitbucketForge()
    kw = {"api_base": "x", "repo": "ws/slug", "index": 7}
    assert f.public_pr_url(None, web_base=None, **kw) == (
        "https://bitbucket.org/ws/slug/pull-requests/7"
    )
    assert f.public_pr_url("https://h/7", web_base=None, **kw) == "https://h/7"


# ---- statuses, refs, pull_files ------------------------------------------

API = "https://api.bitbucket.org"
REPO = "https://api.bitbucket.org/2.0/repositories/ws/slug"


def _st(key, state, when, **kw):
    return {"key": key, "state": state, "updated_on": when, **kw}


def test_statuses_stopped_is_failure_and_unknown_skipped(monkeypatch):
    values = [_st("a", "STOPPED", "1"), _st("b", "WEIRD", "1")]
    _capture(monkeypatch, lambda url: {"values": values})
    f = BitbucketForge()
    assert f.combined_status(API, "ws/slug", "t", SHA) == "failure"
    assert [e["context"] for e in f.all_statuses(API, "ws/slug", "t", SHA)] == ["a"]


def test_statuses_latest_per_key_wins_and_empty_is_none(monkeypatch):
    values = [_st("ci", "FAILED", "1"), _st("ci", "SUCCESSFUL", "2")]
    _capture(monkeypatch, lambda url: {"values": values})
    assert BitbucketForge().combined_status(API, "ws/slug", "t", SHA) == "success"
    _capture(monkeypatch, lambda url: {"values": []})
    assert BitbucketForge().combined_status(API, "ws/slug", "t", SHA) is None
    _capture(monkeypatch, lambda url: [])
    assert BitbucketForge().all_statuses(API, "ws/slug", "t", SHA) == []


def test_status_description_from_failing_entry(monkeypatch):
    values = [_st("ok", "SUCCESSFUL", "1", description="fine"),
              _st("bad", "FAILED", "1", description="boom")]
    _capture(monkeypatch, lambda url: {"values": values})
    f = BitbucketForge()
    assert f.status_description(API, "ws/slug", "t", SHA) == "boom"
    _capture(monkeypatch, lambda url: {"values": values[:1]})
    assert f.status_description(API, "ws/slug", "t", SHA) is None


def test_branch_head_and_none_on_404(monkeypatch):
    f = BitbucketForge()
    seen = _capture(monkeypatch, lambda url: {"target": {"hash": SHA}})
    assert f.branch_head(API, "ws/slug", "t", "fubala/x") == SHA
    assert seen[0][0] == f"{REPO}/refs/branches/fubala/x"

    def boom(url):
        raise pr.PullRequestError("404")

    _capture(monkeypatch, boom)
    assert f.branch_head(API, "ws/slug", "t", "x") is None


def test_compare_merge_base_url(monkeypatch):
    seen = _capture(monkeypatch, lambda url: {"hash": SHA})
    assert BitbucketForge().compare_merge_base(API, "ws/slug", "t", "main", "fubala/x") == SHA
    assert seen[0][0] == f"{REPO}/merge-base/main..fubala/x"
    _capture(monkeypatch, lambda url: {})
    assert BitbucketForge().compare_merge_base(API, "ws/slug", "t", "main", "x") is None


def _calls(monkeypatch, reply=None):
    seen = []

    def fake_call(url, token, method, payload, timeout):
        seen.append((url, method, payload))
        return reply(url) if reply else {}

    monkeypatch.setattr(bitbucket, "_call", fake_call)
    return seen


def test_close_pull_posts_one_decline(monkeypatch):
    seen = _calls(monkeypatch)
    BitbucketForge().close_pull(API, "ws/slug", "t", 7)
    assert seen == [(f"{REPO}/pullrequests/7/decline", "POST", b"{}")]


def test_close_pull_error_propagates(monkeypatch):
    def boom(url):
        raise pr.PullRequestError("already merged")

    _calls(monkeypatch, boom)
    with pytest.raises(pr.PullRequestError):
        BitbucketForge().close_pull(API, "ws/slug", "t", 7)


def test_create_pull_comment_payload(monkeypatch):
    seen = _calls(monkeypatch)
    BitbucketForge().create_pull_comment(API, "ws/slug", "t", 7, "hello")
    (url, method, payload), = seen
    assert url == f"{REPO}/pullrequests/7/comments" and method == "POST"
    assert json.loads(payload) == {"content": {"raw": "hello"}}


def test_list_open_pulls_maps_fields_and_pages(monkeypatch):
    entry = {
        "id": 3, "title": "T", "created_on": "2026-01-01",
        "source": {"branch": {"name": "fubala/x"}, "commit": {"hash": "abc123"}},
    }
    page2 = f"{REPO}/pullrequests?page=2"
    pages = {
        f"{REPO}/pullrequests?state=OPEN&pagelen=50": {
            "values": [entry, "junk", {"title": "no id"}], "next": page2,
        },
        page2: {"values": [dict(entry, id=4)]},
    }
    seen = _calls(monkeypatch, lambda url: pages[url])
    got = BitbucketForge().list_open_pulls(API, "ws/slug", "t")
    assert [s[0] for s in seen] == list(pages)
    assert got[0] == {
        "number": 3, "title": "T", "head_ref": "fubala/x",
        "head_sha": "abc123", "created_at": "2026-01-01",
    }
    assert [g["number"] for g in got] == [3, 4]


def _diff(monkeypatch, replies):
    seen = []

    def fake(url, token, timeout, max_bytes):
        seen.append((url, max_bytes))
        return replies[len(seen) - 1]

    monkeypatch.setattr(bitbucket, "_get_text_no_redirect", fake)
    return seen


def test_pull_diff_passes_cap_and_returns_text(monkeypatch):
    seen = _diff(monkeypatch, [(200, None, "diff --git")])
    assert BitbucketForge().pull_diff(API, "ws/slug", "t", 7, 10) == "diff --git"
    assert seen == [(f"{REPO}/pullrequests/7/diff", 10)]


def test_pull_diff_same_origin_redirect(monkeypatch):
    seen = _diff(monkeypatch, [(302, "/elsewhere/diff", ""), (200, None, "body")])
    assert BitbucketForge().pull_diff(API, "ws/slug", "t", 7, 10) == "body"
    assert seen[1][0] == f"{API}/elsewhere/diff"


def test_pull_diff_foreign_redirect_never_requested(monkeypatch):
    seen = _diff(monkeypatch, [(302, "https://evil.example/x", "")])
    with pytest.raises(pr.PullRequestError) as e:
        BitbucketForge().pull_diff(API, "ws/slug", "SECRET-TOKEN", 7, 10)
    assert len(seen) == 1 and "SECRET-TOKEN" not in str(e.value)


def test_get_text_no_redirect_reads_at_most_max_bytes(monkeypatch):
    class Resp:
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n):
            return ("é" * 10).encode()[:n]

    class Opener:
        def open(self, request, timeout=None):
            return Resp()

    monkeypatch.setattr(bitbucket.urllib.request, "build_opener", lambda *h: Opener())
    status, _, text = bitbucket._get_text_no_redirect(f"{REPO}/x", "t", None, 3)
    assert status == 200 and text == "é\ufffd"


def test_required_contexts_unsupported_without_call(monkeypatch):
    seen = _capture(monkeypatch, lambda url: {})
    with pytest.raises(forge_mod.ForgeUnsupported):
        BitbucketForge().required_contexts(API, "ws/slug", "t", "main")
    assert seen == []


def _no_redirect(monkeypatch, replies):
    seen = []

    def fake(url, token, timeout):
        seen.append(url)
        return replies[len(seen) - 1] if isinstance(replies, list) else replies(url)

    monkeypatch.setattr(bitbucket, "_get_no_redirect", fake)
    return seen


DIFFSTAT = f"{REPO}/pullrequests/7/diffstat"


def _files(token="SECRET-TOKEN"):
    return BitbucketForge().pull_files(API, "ws/slug", token, 7)


def test_pull_files_delete_and_rename(monkeypatch):
    values = [
        {"old": {"path": "gone.txt"}, "new": None},
        {"old": {"path": "a.txt"}, "new": {"path": ".gitea/b.yml"}},
        {"old": {"path": "same"}, "new": {"path": "same"}},
    ]
    _no_redirect(monkeypatch, [(200, None, {"values": values})])
    assert _files() == ["gone.txt", ".gitea/b.yml", "a.txt", "same"]


def test_pull_files_same_origin_redirect(monkeypatch):
    target = f"{API}/elsewhere/diffstat"
    seen = _no_redirect(
        monkeypatch,
        [(302, "/elsewhere/diffstat", None), (200, None, {"values": [{"new": {"path": "x"}}]})],
    )
    assert _files() == ["x"] and seen == [DIFFSTAT, target]


def test_pull_files_foreign_redirect_never_requested(monkeypatch):
    seen = _no_redirect(monkeypatch, [(302, "https://evil.example/x", None)])
    with pytest.raises(pr.PullRequestError) as e:
        _files()
    assert seen == [DIFFSTAT] and "SECRET-TOKEN" not in str(e.value)


def test_pull_files_redirect_without_location_or_third_hop(monkeypatch):
    _no_redirect(monkeypatch, [(302, None, None)])
    with pytest.raises(pr.PullRequestError):
        _files()
    _no_redirect(monkeypatch, [(302, "/a", None)] * 3)
    with pytest.raises(pr.PullRequestError):
        _files()


@pytest.mark.parametrize(
    "answer",
    [
        (200, None, None),
        (200, None, {"values": "x"}),
        (200, None, {"values": [{"new": None, "old": None}]}),
        (404, None, {"values": []}),
        (200, None, {"values": [], "next": "https://evil.example/n"}),
    ],
)
def test_pull_files_fails_closed(monkeypatch, answer):
    seen = _no_redirect(monkeypatch, [answer])
    with pytest.raises(pr.PullRequestError) as e:
        _files()
    assert len(seen) == 1 and "SECRET-TOKEN" not in str(e.value)


def test_pull_files_next_pages_and_cap(monkeypatch):
    page = (200, None, {"values": [{"new": {"path": "p"}}], "next": f"{API}/n"})
    _no_redirect(monkeypatch, lambda url: page)
    with pytest.raises(pr.PullRequestError):
        _files()
    _no_redirect(
        monkeypatch,
        [page, (200, None, {"values": [{"new": {"path": "q"}}]})],
    )
    assert _files() == ["p", "q"]


def test_pull_files_empty_is_empty(monkeypatch):
    _no_redirect(monkeypatch, [(200, None, {"values": []})])
    assert _files() == []


# ---- land poller ----------------------------------------------------------


# ---- merge, branch_merged, delete_branch, unsupported ops ----------------

BASE = "https://api.bitbucket.org"
TASK = BASE + "/2.0/repositories/ws/slug/pullrequests/7/merge/task-status/t1"


def _merge_env(monkeypatch, post, *, pull=None, task=None):
    """Fake _call (PR GETs, task GETs) and _post; returns the request log."""
    monkeypatch.setattr(bitbucket, "MERGE_TASK_INTERVAL", 0)
    seen = []
    pulls = list(pull or [OPEN])

    def fake_call(url, token, method, payload, timeout):
        seen.append((method, url))
        if "task-status" in url:
            return next(task)
        return pulls.pop(0) if len(pulls) > 1 else pulls[0]

    def fake_post(url, token, payload, timeout):
        seen.append(("POST", url, payload))
        return post()

    monkeypatch.setattr(bitbucket, "_call", fake_call)
    monkeypatch.setattr(bitbucket, "_post", fake_post)
    return seen


def _merge():
    BitbucketForge().merge_pull(BASE, "ws/slug", "t", 7, SHA)


def _posts(seen):
    return [r for r in seen if r[0] == "POST"]


def test_merge_sync_200_sends_merge_commit_request(monkeypatch):
    seen = _merge_env(monkeypatch, lambda: (200, None, {}))
    _merge()
    (post,) = _posts(seen)
    assert post[1].endswith("/pullrequests/7/merge")
    assert post[2]["merge_strategy"] == "merge_commit"
    assert post[2]["close_source_branch"] is False
    assert post[2]["message"].startswith("Merged in fubala/x (pull request #7)\n\n")
    assert post[2]["message"].endswith(f"Head: {SHA}")


def test_merge_message_matches_subject_patterns_one_get_before_post(monkeypatch):
    seen = _merge_env(monkeypatch, lambda: (200, None, {}))
    _merge()
    assert [r[0] for r in seen] == ["GET", "POST"]
    msg = _posts(seen)[0][2]["message"]
    assert msg.startswith("Merged in fubala/x (pull request #7)")
    m = BitbucketForge().merge_subject_patterns()[0].match(msg)
    assert m and m.group("ref") == "x" and m.group("pr") == "7"


def test_merge_without_source_branch_name_raises_no_post(monkeypatch):
    nameless = dict(OPEN, source={"commit": {"hash": SHA}})
    seen = _merge_env(monkeypatch, lambda: (200, None, {}), pull=[nameless])
    with pytest.raises(pr.PullRequestError, match="source branch"):
        _merge()
    assert _posts(seen) == []


def test_merge_already_merged_sends_no_post(monkeypatch):
    seen = _merge_env(monkeypatch, lambda: (200, None, {}), pull=[dict(OPEN, state="MERGED")])
    _merge()
    assert _posts(seen) == []


def test_merge_moved_head_sends_no_post(monkeypatch):
    other = dict(OPEN, source={"branch": {"name": "b"}, "commit": {"hash": "b" * 40}})
    seen = _merge_env(monkeypatch, lambda: (200, None, {}), pull=[other])
    with pytest.raises(pr.PullRequestError, match="head moved"):
        _merge()
    assert _posts(seen) == []


def _refuse(code, body):
    def post():
        e = pr._with_http(pr.PullRequestError(f"Bitbucket returned {code}: {body}"), code, body)
        raise e

    return post


def test_merge_conflict_body_is_conflict_with_http(monkeypatch):
    _merge_env(monkeypatch, _refuse(400, "merge conflict in file"))
    with pytest.raises(pr.PullRequestConflictError) as err:
        _merge()
    assert err.value.http_status == 400
    assert "conflict" in err.value.body


def test_merge_already_merged_body_is_success(monkeypatch):
    _merge_env(monkeypatch, _refuse(400, "Pull request is already merged"))
    _merge()


def test_merge_202_polls_task_until_success(monkeypatch):
    task = iter([{"task_status": "PENDING"}, {"task_status": "SUCCESS"}])
    seen = _merge_env(monkeypatch, lambda: (202, TASK, {}), task=task)
    _merge()
    assert len([r for r in seen if "task-status" in r[1]]) == 2


def test_merge_task_failed_is_plain_error(monkeypatch):
    task = iter([{"task_status": "FAILED", "error": "boom"}])
    _merge_env(monkeypatch, lambda: (202, TASK, {}), task=task)
    with pytest.raises(pr.PullRequestError, match="boom") as err:
        _merge()
    assert not isinstance(err.value, pr.PullRequestConflictError)


def test_merge_polls_run_out_then_reget_shows_merged(monkeypatch):
    monkeypatch.setattr(bitbucket, "MERGE_TASK_POLLS", 2)
    merged = dict(OPEN, state="MERGED")
    seen = _merge_env(
        monkeypatch,
        lambda: (202, TASK, {}),
        pull=[OPEN, merged],
        task=iter([{"task_status": "PENDING"}] * 5),
    )
    _merge()
    assert len([r for r in seen if "task-status" in r[1]]) == 2


def test_merge_polls_run_out_still_open_is_transient(monkeypatch):
    monkeypatch.setattr(bitbucket, "MERGE_TASK_POLLS", 1)
    _merge_env(monkeypatch, lambda: (202, TASK, {}), task=iter([{"task_status": "PENDING"}]))
    with pytest.raises(pr.TransientPullRequestError, match="still pending"):
        _merge()


def test_merge_foreign_origin_location_never_requested(monkeypatch):
    foreign = "https://evil.example/task"
    seen = _merge_env(monkeypatch, lambda: (202, foreign, {}), task=iter([]))
    with pytest.raises(pr.TransientPullRequestError):
        _merge()
    assert not any(foreign in r[1] for r in seen)


def test_branch_merged_true_false_and_raising(monkeypatch):
    f = BitbucketForge()
    merged = dict(OPEN, state="MERGED", merge_commit={"hash": "c" * 40})
    seen = _capture(
        monkeypatch, lambda url: {"hash": SHA} if "merge-base" in url else merged
    )
    assert f.branch_merged(BASE, "ws/slug", "t", SHA, "main", pr_index=7) == (True, "c" * 40)
    assert f"/merge-base/main..{SHA}" in seen[0][0]
    _capture(monkeypatch, lambda url: {"hash": "d" * 40})
    assert f.branch_merged(BASE, "ws/slug", "t", SHA, "main") == (False, None)

    def boom(url):
        raise pr.PullRequestError("nope")

    _capture(monkeypatch, boom)
    with pytest.raises(pr.PullRequestError):
        f.branch_merged(BASE, "ws/slug", "t", SHA, "main")


@pytest.mark.parametrize(
    "op", ["update_branch", "find_latest_workflow_run", "rerun_workflow_run"]
)
def test_unsupported_ops_send_no_request(monkeypatch, op):
    seen = _capture(monkeypatch, lambda url: {})
    with pytest.raises(forge_mod.ForgeUnsupported, match="Bitbucket Cloud has no"):
        getattr(BitbucketForge(), op)(BASE, "ws/slug", "t", 7)
    assert seen == []


class _Forge:
    supports_land_job_off = False

    def __init__(self, status):
        self.status = status
        self.merges = 0

    def ci_paths(self):
        return ("bitbucket-pipelines.yml",)

    def get_pull(self, *a, **k):
        return _pull_info(OPEN, SHA)

    def combined_status(self, *a, **k):
        return self.status

    def pull_files(self, *a, **k):
        return []

    def branch_head(self, *a, **k):
        return None

    def compare_merge_base(self, *a, **k):
        return None

    def expired_build_policies(self, *a, **k):
        return []

    def update_branch(self, *a, **k):
        raise pr.PullRequestUpToDateError("up to date")

    def merge_pull(self, *a, **k):
        self.merges += 1


@pytest.fixture
def landing(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("tok\n")
    engine = create_engine(f"sqlite:///{tmp_path / 'c.db'}")
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0.0)
    with Session(engine) as db:
        project = Project(
            name="p", root=str(tmp_path), delivery=ProjectDelivery.PUSH,
            pr_api_base="https://api.bitbucket.org", pr_repo="ws/slug", pr_base_branch="main",
            pr_token_file=str(token),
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


def _poll(db, story, forge, monkeypatch, times):
    monkeypatch.setattr(forge_mod, "forge_for", lambda project: forge)
    for _ in range(times):
        runner._watch_one_landing(db, story)


def test_pending_status_with_none_mergeable_never_conflicts(landing, monkeypatch):
    db, story = landing
    rounds = []
    monkeypatch.setattr(runner, "start_conflict_round", lambda *a, **k: rounds.append(a) or True)
    _poll(db, story, _Forge("pending"), monkeypatch, 3)
    assert rounds == []
    assert not (story.land_state or "").startswith(runner._LAND_CONFLICT)
    assert story.status == StoryStatus.LANDING


@pytest.mark.usefixtures("stub_proof")
def test_success_status_with_none_mergeable_lands(landing, monkeypatch):
    db, story = landing
    _poll(db, story, _Forge("success"), monkeypatch, 2)
    assert story.status == StoryStatus.DONE
