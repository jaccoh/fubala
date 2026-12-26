"""Azure DevOps land poller: PR state, check verdict and unsupported ops, over a
faked `_call` with a known PAT."""

import io
import json
import urllib.error
import urllib.parse
import urllib.request

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app import azure_devops, pr, runner
from app.azure_devops import AzureDevOpsForge
from app.forge import ForgeUnsupported
from app.models import Project, ProjectDelivery, Story, StoryEvent, StoryStatus

ORG = "https://dev.azure.com/acme"
REPO = "proj/my repo"
PAT = "s3cr3t-pat-value"
SHA = "abc123"
PR_URL = f"{ORG}/proj/_apis/git/repositories/my%20repo/pullrequests/7"


def _pull(status="active", merge_status="succeeded", **kw):
    body = {
        "status": status,
        "mergeStatus": merge_status,
        "lastMergeSourceCommit": {"commitId": SHA},
        "lastMergeCommit": {"commitId": "merge1"},
        "targetRefName": "refs/heads/main",
        "repository": {"project": {"id": "pid-1"}},
    }
    body.update(kw)
    return body


def _fake(monkeypatch, pull, statuses=(), policies=(), urls=None, calls=None):
    def fake_call(url, pat, method, payload, timeout):
        assert pat == PAT
        if urls is not None:
            urls.append(url)
        if calls is not None:
            calls.append((method, url, payload))
        parts = urllib.parse.urlsplit(url)
        version = urllib.parse.parse_qs(parts.query).get("api-version", [None])[0]
        want = "7.1-preview.1" if "/policy/evaluations" in parts.path else "7.1"
        if version != want:
            raise pr.PullRequestError(
                f"Azure DevOps returned 400 Bad Request for {method} {url}: "
                f'{{"message":"The requested '
                f'version \\"{version}\\" of the resource is under preview.","typeKey":'
                '"VssInvalidPreviewVersionException"}'
            )
        if "/statuses" in url:
            return {"value": list(statuses)}
        if "/policy/evaluations" in url:
            assert "vstfs:///CodeReview/CodeReviewId/pid-1/7" in url
            return {"value": list(policies)}
        return pull

    monkeypatch.setattr(azure_devops, "_call", fake_call)
    azure_devops._PR_BY_COMMIT.clear()


@pytest.mark.parametrize(
    "pull,expected",
    [
        (_pull("active"), {"state": "open", "merged": False, "mergeable": True}),
        (_pull("completed"), {"state": "closed", "merged": True, "merge_commit_sha": "merge1"}),
        (_pull("abandoned"), {"state": "closed", "merged": False, "merge_commit_sha": None}),
        (_pull("active", "conflicts"), {"mergeable": False}),
        (_pull("active", "queued"), {"mergeable": None}),
    ],
)
def test_get_pull_mapping(monkeypatch, pull, expected):
    _fake(monkeypatch, pull)
    info = AzureDevOpsForge().get_pull(ORG + "/", REPO, PAT, 7)
    assert info["head_sha"] == SHA and info["base_ref"] == "main" and info["merge_base"] is None
    for key, value in expected.items():
        assert info[key] == value


def _st(state, name="ci", id=None, iteration=None, created=None, genre="g"):
    entry = {"state": state, "context": {"genre": genre, "name": name}}
    if id is not None:
        entry["id"] = id
    if iteration is not None:
        entry["iterationId"] = iteration
    if created is not None:
        entry["creationDate"] = created
    return entry


def _history_18287():
    cc = "codecoverage"
    return [
        _st(None, cc, 1, 1, "2026-11-16T07:36:35.8120041Z", "fubala-smoke-check"),
        _st("pending", cc, 2, 1, "2026-11-16T07:39:21.4866441Z", "fubala-smoke-check"),
        _st("notApplicable", cc, 3, 1, "2026-11-16T07:39:21.6911573Z", "fubala-smoke-check"),
    ]


def _pol(status, blocking=True, name="Build"):
    config = {"isBlocking": blocking, "type": {"displayName": name}}
    return {"status": status, "configuration": config}


@pytest.mark.parametrize(
    "statuses,policies,verdict",
    [
        ([], [], None),
        ([_st("succeeded")], [], "success"),
        ([], [_pol("approved")], "success"),
        ([_st("succeeded")], [_pol("approved"), _pol("notApplicable")], "success"),
        ([_st("failed")], [], "failure"),
        ([_st("error")], [], "failure"),
        ([], [_pol("rejected")], "failure"),
        ([], [_pol("broken")], "failure"),
        ([], [_pol("rejected", blocking=False)], None),
        ([_st("succeeded")], [_pol("rejected", blocking=False)], "success"),
        ([_st("pending")], [], "pending"),
        ([], [_pol("queued")], "pending"),
        ([], [_pol("running")], "pending"),
        ([_st("succeeded")], [_pol("running")], "pending"),
        ([_st("pending")], [_pol("rejected")], "failure"),
        ([_st("failed")], [_pol("approved")], "failure"),
        (_history_18287(), [_pol("approved")], "success"),
        (list(reversed(_history_18287())), [_pol("approved")], "success"),
        (_history_18287(), [], None),
        ([_st("notApplicable")], [], None),
        ([_st(None)], [], None),
        ([_st("notApplicable")], [_pol("approved")], "success"),
        ([_st(None)], [_pol("approved")], "success"),
        ([_st("succeeded", id=2), _st("pending", id=1)], [], "success"),
        ([_st("failed", id=2), _st("succeeded", id=1)], [], "failure"),
        (
            [
                _st("succeeded", id=2, iteration=2, created="2026-11-16T07:00:00.0000000Z"),
                _st("failed", id=1, iteration=1, created="2026-11-16T08:00:00.0000000Z"),
            ],
            [],
            "success",
        ),
        (
            [_st("succeeded", "a"), _st("pending", "b", id=1), _st("succeeded", "b", id=0)],
            [],
            "pending",
        ),
    ],
)
def test_checks_verdict(monkeypatch, statuses, policies, verdict):
    _fake(monkeypatch, _pull(), statuses, policies)
    forge = AzureDevOpsForge()
    forge.get_pull(ORG, REPO, PAT, 7)
    assert forge.combined_status(ORG, REPO, PAT, SHA) == verdict
    description = forge.status_description(ORG, REPO, PAT, SHA)
    if verdict == "failure":
        assert description and PAT not in description and "http" not in description
    else:
        assert description is None


def test_failure_description_names_policy_or_status(monkeypatch):
    _fake(monkeypatch, _pull(), [], [_pol("rejected", name="Build validation")])
    forge = AzureDevOpsForge()
    forge.get_pull(ORG, REPO, PAT, 7)
    assert "Build validation" in forge.status_description(ORG, REPO, PAT, SHA)
    _fake(monkeypatch, _pull(), [_st("failed", "unit")], [])
    forge.get_pull(ORG, REPO, PAT, 7)
    assert "unit" in forge.status_description(ORG, REPO, PAT, SHA)


def test_unknown_commit_gives_none_after_restart(monkeypatch):
    _fake(monkeypatch, _pull(), [_st("failed")], [])
    assert AzureDevOpsForge().combined_status(ORG, REPO, PAT, SHA) is None


@pytest.mark.parametrize(
    "op",
    [
        "update_branch",
        "find_latest_workflow_run",
        "rerun_workflow_run",
        "failed_job_logs",
        "failed_job_logs_with_run",
    ],
)
def test_unsupported_ops_raise(op):
    with pytest.raises(ForgeUnsupported, match=op):
        getattr(AzureDevOpsForge(), op)(ORG, REPO, PAT, 1)


# ---- runner ---------------------------------------------------------------


@pytest.fixture
def landing(tmp_path):
    token = tmp_path / "token"
    token.write_text(PAT + "\n")
    engine = create_engine(f"sqlite:///{tmp_path / 'ado.db'}")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        project = Project(
            name="p", root=str(tmp_path), delivery=ProjectDelivery.PUSH, forge="azure_devops",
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


@pytest.mark.usefixtures("stub_proof")
def test_runner_completed_pr_is_done(landing, monkeypatch):
    db, story = landing
    _fake(monkeypatch, _pull("completed"))
    runner._watch_one_landing(db, story)
    assert story.status == StoryStatus.DONE


def test_runner_red_checks_go_to_human_review(landing, monkeypatch):
    db, story = landing
    _fake(monkeypatch, _pull(), [_st("failed")], [])
    runner._watch_one_landing(db, story)
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.error.startswith("land failed:")


@pytest.mark.usefixtures("stub_proof")
def test_runner_superseded_pending_reaches_merge_after_dwell(landing, monkeypatch):
    db, story = landing
    calls = []
    _fake(monkeypatch, _pull(), _history_18287(), [_pol("approved")], calls=calls)
    runner._watch_one_landing(db, story)
    assert story.status == StoryStatus.LANDING
    assert story.land_state.startswith("land_green")
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0)
    runner._watch_one_landing(db, story)
    patches = [c for c in calls if c[0] == "PATCH" and c[1].split("?")[0] == PR_URL]
    assert patches and json.loads(patches[0][2])["status"] == "completed"
    assert PAT not in (story.error or "")
    assert all(PAT not in json.dumps(n) for n in _notes(db, story))


def test_policy_evaluations_url_pinned(monkeypatch):
    urls = []
    _fake(monkeypatch, _pull(), urls=urls)
    forge = AzureDevOpsForge()
    forge.get_pull(ORG, REPO, PAT, 7)
    forge.combined_status(ORG, REPO, PAT, SHA)
    assert (
        f"{ORG}/proj/_apis/policy/evaluations?artifactId=vstfs:///CodeReview/CodeReviewId/pid-1/7"
        "&api-version=7.1-preview.1"
    ) in urls
    assert urls[0].endswith("?api-version=7.1")
    assert [u for u in urls if "/statuses" in u][0].endswith("?api-version=7.1")


def test_fake_rejects_wrong_policy_api_version(monkeypatch):
    _fake(monkeypatch, _pull())
    forge = AzureDevOpsForge()
    forge.get_pull(ORG, REPO, PAT, 7)
    monkeypatch.setattr(azure_devops, "POLICY_API_VERSION", "7.1")
    with pytest.raises(pr.PullRequestError):
        forge.combined_status(ORG, REPO, PAT, SHA)


def test_http_error_does_not_leak_pat(monkeypatch):
    _fake(monkeypatch, _pull())
    forge = AzureDevOpsForge()
    forge.get_pull(ORG, REPO, PAT, 7)
    monkeypatch.undo()
    azure_devops._PR_BY_COMMIT[(ORG, REPO, SHA)] = (7, "pid-1")
    body = b'{"typeKey":"VssInvalidPreviewVersionException","message":"under preview"}'

    def boom(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(pr.PullRequestError) as exc:
        forge.combined_status(ORG, REPO, PAT, SHA)
    assert PAT not in str(exc.value) and azure_devops._basic(PAT) not in str(exc.value)


# ---- expired build policy re-queue -----------------------------------------


def _expired(eval_id="ev-1"):
    return {
        "status": "queued",
        "evaluationId": eval_id,
        "context": {"isExpired": True},
        "configuration": {
            "isBlocking": True,
            "type": {"displayName": "Build"},
            "settings": {"buildDefinitionId": 890},
        },
    }


def _requeue_setup(monkeypatch, heads, patch_error=None):
    """Fake ADO plus a mutable target head; returns the recorded calls."""
    calls = []
    _fake(monkeypatch, _pull(), [], [_expired()], calls=calls)
    inner = azure_devops._call

    def call(url, pat, method, payload, timeout):
        if method == "PATCH" and "/policy/evaluations/" in url:
            calls.append((method, url, payload))
            if patch_error:
                raise patch_error
            return {}
        return inner(url, pat, method, payload, timeout)

    monkeypatch.setattr(azure_devops, "_call", call)
    monkeypatch.setattr(
        AzureDevOpsForge, "branch_head", lambda self, *a, **k: heads[0], raising=False
    )
    return calls


def _eval_patches(calls):
    return [c for c in calls if c[0] == "PATCH" and "/policy/evaluations/" in c[1]]


def test_expired_build_policies_lists_only_blocking_expired(monkeypatch):
    stale = _expired("ev-2")
    stale["context"] = {}
    _fake(monkeypatch, _pull(), [], [_expired(), stale, _pol("queued")])
    forge = AzureDevOpsForge()
    assert forge.expired_build_policies(ORG, REPO, PAT, SHA) == []  # unknown commit
    forge.get_pull(ORG, REPO, PAT, 7)
    assert forge.expired_build_policies(ORG, REPO, PAT, SHA) == [
        {"evaluation_id": "ev-1", "policy_name": "Build", "build_definition_id": 890}
    ]


def test_runner_requeues_expired_policy_once_per_target_head(landing, monkeypatch):
    db, story = landing
    heads = ["m1"]
    calls = _requeue_setup(monkeypatch, heads)
    runner._watch_one_landing(db, story)  # first sighting: stamp only
    assert story.land_state.startswith("land_policy_expired:ev-1:m1:")
    assert not _eval_patches(calls)
    runner._watch_one_landing(db, story)  # inside the dwell
    assert not _eval_patches(calls)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0)
    runner._watch_one_landing(db, story)
    patches = _eval_patches(calls)
    assert len(patches) == 1
    assert patches[0][1] == (
        f"{ORG}/proj/_apis/policy/evaluations/ev-1?api-version=7.1-preview.1"
    )
    assert story.status == StoryStatus.LANDING
    assert [n for n in _notes(db, story) if n.get("policy_requeued")]
    runner._watch_one_landing(db, story)  # same target head: no second PATCH
    assert len(_eval_patches(calls)) == 1
    heads[0] = "m2"
    runner._watch_one_landing(db, story)  # new head: re-stamp
    runner._watch_one_landing(db, story)
    assert len(_eval_patches(calls)) == 2
    assert story.status == StoryStatus.LANDING


def test_runner_requeue_403_parks_at_human_review(landing, monkeypatch):
    db, story = landing
    err = pr.PullRequestError(f"Azure DevOps returned 403 Forbidden for PATCH {ORG}/x: denied")
    calls = _requeue_setup(monkeypatch, ["m1"], patch_error=err)
    monkeypatch.setattr(runner, "LAND_GREEN_UNMERGED_MIN_DWELL", 0)
    runner._watch_one_landing(db, story)
    runner._watch_one_landing(db, story)
    assert len(_eval_patches(calls)) == 1
    assert story.status == StoryStatus.HUMAN_REVIEW
    assert story.land_state is None
    assert "PR 7" in story.error and "'Build'" in story.error and "ev-1" in story.error
    assert "press Queue on the PR or give the PAT Build: read & execute" in story.error
    assert PAT not in story.error
    assert all(PAT not in json.dumps(n) for n in _notes(db, story))


def test_runner_gitea_pending_unaffected(landing, monkeypatch):
    db, story = landing
    _fake(monkeypatch, _pull(), [], [_pol("queued")])
    monkeypatch.setattr(
        AzureDevOpsForge,
        "expired_build_policies",
        lambda self, *a, **k: (_ for _ in ()).throw(ForgeUnsupported("x")),
    )
    runner._watch_one_landing(db, story)
    assert story.status == StoryStatus.LANDING
    assert story.land_state is None
