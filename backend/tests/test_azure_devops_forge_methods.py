"""AzureDevOpsForge: public_pr_url, branch_head, compare_merge_base, branch_merged,
and the protocol contract (every Forge method is defined; unsupported ones are stubs)."""

import inspect
import json

import pytest

from app import azure_devops, pr
from app.azure_devops import UNSUPPORTED, AzureDevOpsForge
from app.forge import Forge, ForgeUnsupported

ORG = "https://dev.azure.com/acme"
REPO = "proj/app"
SHA = "a" * 40
F = AzureDevOpsForge()


def _fake(monkeypatch, result):
    seen: list[str] = []

    def fake_call(url, pat, method, payload, timeout):
        seen.append(url)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(azure_devops, "_call", fake_call)
    return seen


@pytest.mark.parametrize(
    "html_url,expected",
    [
        ("https://x/y", "https://x/y"),
        (None, f"{ORG}/proj/_git/app/pullrequest/7"),
    ],
)
def test_public_pr_url(html_url, expected):
    got = F.public_pr_url(
        html_url, api_base=ORG + "/", web_base="https://ignored", repo=REPO, index=7
    )
    assert got == expected


@pytest.mark.parametrize(
    "result,expected",
    [
        ({"value": [{"name": "refs/heads/fubala/1x", "objectId": "bad"},
                    {"name": "refs/heads/fubala/1", "objectId": SHA}]}, SHA),
        ({"value": [{"name": "refs/heads/fubala/1x", "objectId": "bad"}]}, None),
        ({"value": []}, None),
        (None, None),
        (pr.PullRequestError("boom"), None),
    ],
)
def test_branch_head(monkeypatch, result, expected):
    seen = _fake(monkeypatch, result)
    assert F.branch_head(ORG, REPO, "t", "fubala/1") == expected
    assert "filter=heads/fubala/1" in seen[0]


@pytest.mark.parametrize(
    "ref,kind", [(SHA, "commit"), ("main", "branch"), ("fubala/1", "branch")]
)
def test_compare_merge_base(monkeypatch, ref, kind):
    seen = _fake(monkeypatch, {"commonCommit": "c" * 40, "aheadCount": 2})
    assert F.compare_merge_base(ORG, REPO, "t", ref, "main") == "c" * 40
    assert f"baseVersionType={kind}" in seen[0] and "targetVersionType=branch" in seen[0]


@pytest.mark.parametrize("result", [pr.PullRequestError("x"), {}, None])
def test_compare_merge_base_none(monkeypatch, result):
    _fake(monkeypatch, result)
    assert F.compare_merge_base(ORG, REPO, "t", "main", "h") is None


@pytest.mark.parametrize(
    "ahead,expected", [(0, (True, None)), (3, (False, None))]
)
def test_branch_merged_by_diff(monkeypatch, ahead, expected):
    _fake(monkeypatch, {"aheadCount": ahead, "commonCommit": SHA})
    assert F.branch_merged(ORG, REPO, "t", "fubala/1", "main") == expected


def test_branch_merged_by_completed_pr(monkeypatch):
    _fake(monkeypatch, {"status": "completed", "lastMergeCommit": {"commitId": "m" * 40}})
    assert F.branch_merged(ORG, REPO, "t", "fubala/1", "main", pr_index=5) == (True, "m" * 40)


def test_branch_merged_active_pr_falls_back_to_diff(monkeypatch):
    seen = _fake(monkeypatch, {"status": "active", "aheadCount": 1})
    assert F.branch_merged(ORG, REPO, "t", "fubala/1", "main", pr_index=5) == (False, None)
    assert len(seen) == 2


def test_branch_merged_raises_on_error(monkeypatch):
    _fake(monkeypatch, pr.PullRequestError("boom"))
    with pytest.raises(pr.PullRequestError):
        F.branch_merged(ORG, REPO, "t", "fubala/1", "main")


PROTOCOL = {n for n, _ in inspect.getmembers(Forge, inspect.isfunction) if not n.startswith("_")}


def test_protocol_is_fully_defined():
    assert PROTOCOL
    assert PROTOCOL <= set(AzureDevOpsForge.__dict__)
    assert UNSUPPORTED <= PROTOCOL


@pytest.mark.parametrize("name", sorted(UNSUPPORTED))
def test_unsupported_methods_raise(name):
    with pytest.raises(ForgeUnsupported):
        getattr(F, name)(ORG, REPO, "t", 1)


@pytest.mark.parametrize("name", sorted(PROTOCOL - UNSUPPORTED))
def test_supported_methods_are_not_stubs(monkeypatch, name):
    monkeypatch.setattr(azure_devops, "_call", lambda *a, **k: {})
    params = inspect.signature(getattr(Forge, name)).parameters
    kwargs = {}
    args = [ORG, REPO, "t"]
    if name == "public_pr_url":
        args, kwargs = [None], dict(api_base=ORG, web_base=None, repo=REPO, index=1)
    else:
        for p in list(params)[4:]:
            required = params[p].default is inspect.Parameter.empty
            if required and params[p].kind != params[p].KEYWORD_ONLY:
                args.append(1 if p in ("index", "pr_index") else "x")
    try:
        getattr(F, name)(*args, **kwargs)
    except ForgeUnsupported:
        pytest.fail(f"{name} is a ForgeUnsupported stub but not in UNSUPPORTED")
    except Exception:  # noqa: BLE001 — any other failure on a minimal payload is fine
        pass


SIX = ("ci_paths", "merge_subject_patterns", "supports_train", "failed_job_logs_with_run",
       "delete_branch", "required_contexts")


def test_six_methods_are_defined_on_the_class():
    for name in SIX:
        assert name in AzureDevOpsForge.__dict__, name


def test_other_four_values():
    assert F.ci_paths() == ("azure-pipelines.yml", ".azure-pipelines/")
    story_re, train_re = F.merge_subject_patterns()
    assert story_re.match("Merged PR 12: My story")["pr"] == "12"
    assert not train_re.match("Merged PR 12: My story")
    assert F.supports_train is False
    with pytest.raises(ForgeUnsupported):
        F.failed_job_logs_with_run(ORG, REPO, "t", SHA)


def _delete_calls(monkeypatch, tip, post_result=None):
    posts = []
    monkeypatch.setattr(F, "branch_head", lambda *a, **k: tip)

    def fake_call(url, pat, method, payload, timeout):
        posts.append((url, method, json.loads(payload)))
        return post_result

    monkeypatch.setattr(azure_devops, "_call", fake_call)
    return posts


def test_delete_branch_payload(monkeypatch):
    posts = _delete_calls(monkeypatch, SHA, {"value": [{"success": True}]})
    F.delete_branch(ORG, REPO, "t", "fubala/1")
    [(url, method, body)] = posts
    assert method == "POST" and "/proj/_apis/git/repositories/app/refs?api-version=" in url
    assert body == [{"name": "refs/heads/fubala/1", "oldObjectId": SHA, "newObjectId": "0" * 40}]


def test_delete_branch_missing_sends_no_post(monkeypatch):
    posts = _delete_calls(monkeypatch, None)
    F.delete_branch(ORG, REPO, "t", "fubala/1")
    assert posts == []


def test_delete_branch_failure_raises_without_token(monkeypatch):
    _delete_calls(monkeypatch, SHA, {"value": [{"success": False, "updateStatus": "denied"}]})
    with pytest.raises(pr.PullRequestError, match="denied") as exc:
        F.delete_branch(ORG, REPO, "SECRET-TOKEN", "fubala/1")
    assert "SECRET-TOKEN" not in str(exc.value)


BUILD = azure_devops._BUILD_POLICY
STATUS = azure_devops._STATUS_POLICY


def _policy(kind=STATUS, scope=None, enabled=True, blocking=True, **settings):
    settings.setdefault("scope", scope or [{"repositoryId": "rid", "refName": "refs/heads/main",
                                           "matchKind": "Exact"}])
    return {"isEnabled": enabled, "isBlocking": blocking,
            "type": {"id": kind, "displayName": "Build"}, "settings": settings}


def _contexts(monkeypatch, policies, repo_info=None):
    monkeypatch.setattr(
        azure_devops, "_call", lambda *a, **k: {"id": "rid"} if repo_info is None else repo_info
    )
    if isinstance(policies, Exception):
        def paged(*a, **k):
            raise policies
    else:
        def paged(*a, **k):
            return policies
    monkeypatch.setattr(azure_devops, "_call_paged", paged)
    return F.required_contexts(ORG, REPO, "t", "main")


def test_required_contexts_exact_prefix_and_names(monkeypatch):
    prefix = [{"repositoryId": None, "refName": "refs/heads/", "matchKind": "Prefix"}]
    got = _contexts(monkeypatch, [
        _policy(statusGenre="ci", statusName="build"),
        _policy(BUILD, prefix, displayName="Pipeline"),
        _policy(BUILD, prefix),
        _policy(BUILD, prefix, displayName="Pipeline"),
    ])
    assert got == ["ci/build", "Pipeline", "Build"]


@pytest.mark.parametrize(
    "policy",
    [
        _policy(scope=[{"refName": "refs/heads/other", "matchKind": "Exact"}], statusName="x"),
        _policy(scope=[{"repositoryId": "zzz", "refName": "refs/heads/main",
                        "matchKind": "Exact"}], statusName="x"),
        _policy(enabled=False, statusName="x"),
        _policy(blocking=False, statusName="x"),
        _policy(kind="other-type", statusName="x"),
    ],
)
def test_required_contexts_skips_policy(monkeypatch, policy):
    assert _contexts(monkeypatch, [policy]) is None


def test_required_contexts_repo_wide_policy(monkeypatch):
    got = _contexts(monkeypatch, [_policy(scope=[{"repositoryId": None}], statusName="x")])
    assert got == ["x"]


@pytest.mark.parametrize("policies", [[], pr.PullRequestError("policy list truncated")])
def test_required_contexts_none(monkeypatch, policies):
    assert _contexts(monkeypatch, policies) is None


def test_required_contexts_no_repo_id(monkeypatch):
    assert _contexts(monkeypatch, [_policy(statusName="x")], repo_info={}) is None


class _Resp:
    def __init__(self, body, token=None):
        self._body = json.dumps(body).encode()
        self.headers = {"x-ms-continuationtoken": token} if token else {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_call_paged_joins_pages(monkeypatch):
    urls = []
    pages = [_Resp({"value": [1]}, "tok/1"), _Resp({"value": [2]})]

    def fake_urlopen(request, timeout=None):
        urls.append(request.full_url)
        return pages.pop(0)

    monkeypatch.setattr(azure_devops.urllib.request, "urlopen", fake_urlopen)
    assert azure_devops._call_paged(f"{ORG}/x?api-version=7.1", "t", None) == [1, 2]
    assert "continuationToken" not in urls[0]
    assert urls[1].endswith("&continuationToken=tok%2F1")


def test_call_paged_truncation_raises(monkeypatch):
    monkeypatch.setattr(
        azure_devops.urllib.request, "urlopen", lambda r, timeout=None: _Resp({"value": []}, "t")
    )
    with pytest.raises(pr.PullRequestError, match="truncated"):
        azure_devops._call_paged(f"{ORG}/x?api-version=7.1", "t", None)
