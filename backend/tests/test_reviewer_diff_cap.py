"""Tests for Fubala prompt 007: the AI reviewer always gets the whole diff.

Acceptance criteria verified:
1. Workspaces diff supports capped (UI display) and uncapped (reviewer) output,
   marking truncated diffs clearly with notice text.
2. A diff over DIFF_CHUNK_SIZE is split per file, never inside a file, and no
   file is dropped.
3. Regression test: a story with a diff over the threshold gets one review
   prompt per file plus a summary, and the verdict references content from
   the LAST file.
"""

import subprocess
import time

from fastapi.testclient import TestClient
from headless_helpers import TakeInGW, cli_prompts, use_script_fake

from app import workspaces
from app.main import create_app
from app.runner import StoryRunner, split_diff_files


def init_repo(tmp_path) -> str:
    repo = tmp_path / "project"
    repo.mkdir()
    (repo / "README.md").write_text("# demo repo\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return str(repo)


def test_workspaces_diff_capped_and_uncapped(tmp_path):
    """AC1: 60k cap remains for UI/payload display clearly marked truncated;
    pass max_chars=None for complete raw diff."""
    repo = init_repo(tmp_path)
    wt, base, _ = workspaces.create(repo, "story_diff_cap")

    # Create a large diff (~75,000 characters)
    large_payload = "X" * 100 + "\n"
    content = large_payload * 750
    marker = "UNIQUE_MARKER_PAST_60K_BOUNDARY"
    (wt / "large_file.py").write_text(content + marker + "\n")

    # Default call (used for UI code_diff payload) caps at 60_000 and adds note
    diff_capped = workspaces.diff(repo, "story_diff_cap", base)
    assert len(diff_capped) > 60_000
    assert "[... diff truncated at 60000 characters ...]" in diff_capped
    assert marker not in diff_capped

    # Uncapped call (used by code reviewer) has complete diff including marker
    diff_uncapped = workspaces.diff(repo, "story_diff_cap", base, max_chars=None)
    assert "[... diff truncated" not in diff_uncapped
    assert marker in diff_uncapped
    assert len(diff_uncapped) > 75_000


def test_split_diff_files_boundaries():
    """AC2: split_diff_files returns whole files and gives back the input."""
    short = "diff --git a/f1.py b/f1.py\n+print('hello')\n"
    assert split_diff_files(short) == [short]

    file1 = "diff --git a/f1.py b/f1.py\n" + "+line\n" * 10
    file2 = "diff --git a/f2.py b/f2.py\n" + "+other\n" * 10
    assert split_diff_files(file1 + file2) == [file1, file2]

    # a huge single file is never cut
    huge_file = "diff --git a/huge.py b/huge.py\n" + "+line_with_content\n" * 5000
    assert split_diff_files(huge_file + file1) == [huge_file, file1]


def test_concurrent_diffs_never_see_each_others_scratch_index(tmp_path):
    """Two simultaneous diff() calls (board poll + code reviewer) must not
    corrupt each other: with a shared scratch-index path, one caller's
    unlink landed between the other's `add -A` and its `diff`, so git
    compared against a missing (empty) index and reported every tracked
    file as deleted."""
    import threading

    repo = init_repo(tmp_path)
    wt, base, _ = workspaces.create(repo, "story_scratch_race")
    (wt / "part1.py").write_text("# part 1\n" + "A = 1\n" * 150)
    (wt / "part2.py").write_text("# part 2\n" + "B = 2\n" * 150)
    workspaces.commit(repo, "story_scratch_race", "coder output")

    results: dict[str, str] = {}
    errors: list[Exception] = []

    def run(name: str, cap: int | None) -> None:
        try:
            results[name] = workspaces.diff(repo, "story_scratch_race", base, max_chars=cap)
        except Exception as e:  # noqa: BLE001 — test collects failures
            errors.append(e)

    threads = [
        threading.Thread(target=run, args=(f"t{i}", cap))
        for i, cap in enumerate([None, 60_000, None, 60_000, None, 60_000])
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    for name, d in results.items():
        assert "part1.py" in d and "part2.py" in d, name
        assert "README.md" not in d, (name, d[:200])
        # a clean worktree diff must never read like a mass deletion
        assert not any(
            line.startswith("-# demo repo") for line in d.splitlines()
        ), name


def test_code_reviewer_gets_a_large_diff_one_file_per_prompt(
    tmp_path, monkeypatch, legacy_review
):
    """AC2 & AC3: a diff over the threshold reaches the reviewer one whole
    file per prompt plus a summary prompt, nothing is cut or listed as not
    shown, and the verdict can reference content from the last file."""
    repo = init_repo(tmp_path)
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "diff_cap.db"))

    # threshold at 2,000 chars: part1.py plus part2.py are over it
    monkeypatch.setattr("app.runner.DIFF_CHUNK_SIZE", 2000)
    turns: list[str] = []
    review_turn = StoryRunner._review_turn

    async def spy(self, story_id, messages, **kw):
        turns.append(messages[-1]["content"])
        return await review_turn(self, story_id, messages, **kw)

    monkeypatch.setattr(StoryRunner, "_review_turn", spy)

    marker_final = "MARKER_VERIFIED_IN_FINAL_CHUNK_77831"

    class ChunkReviewGateway(TakeInGW):
        """Script mode writes one file per code round, so part2.py comes from
        a verify fix round; the code review is answered here."""

        def __init__(self):
            super().__init__(
                write_path="part1.py",
                write_content="# part 1\n" + "A = 1\n" * 150,
                extra_env={
                    "FAKE_CLAUDE_FIX_PATH": "part2.py",
                    "FAKE_CLAUDE_FIX_CONTENT": (
                        f"# part 2\nKEY = '{marker_final}'\n" + "B = 2\n" * 150
                    ),
                },
            )
            self.review_prompt = ""

        async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None):
            from app.providers import Delta as D
            from app.providers import Usage as U

            prompt = messages[-1].get("content") or ""
            if not prompt.startswith("=== CODE REVIEW REQUEST"):
                async for ev in super().stream_chat(
                    model=model, messages=messages, tools=tools,
                    max_output_tokens=max_output_tokens,
                ):
                    yield ev
                return
            self.prompts.append(prompt)
            self.review_prompt = prompt
            yield D(
                text=(
                    f"Read part2.py from the worktree: found expected marker '{marker_final}'. "
                    "All checks pass.\n\nVERDICT: APPROVED"
                )
            )
            yield U(prompt_tokens=10, completion_tokens=10)

    gateway = ChunkReviewGateway()
    log = use_script_fake(tmp_path, monkeypatch, gateway)
    with TestClient(create_app(gateway=gateway)) as client:
        client.patch(
            "/api/v1/settings",
            json={
                "story_poll_interval": 0.05,
                "project_root": repo,
                "write_tools_enabled": True,
                "default_model": "echo/dev",
                "verify_command": "test -f part2.py",
                "verify_fix_rounds": 2,
            },
        )
        story = client.post(
            "/api/v1/stories", json={"title": "multi-chunk story", "execution": "headless"}
        ).json()
        client.post(f"/api/v1/stories/{story['id']}/queue")

        # Wait for spec review -> human_review
        deadline = time.time() + 30
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{story['id']}").json()
            if cur["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert cur["status"] == "human_review", cur.get("error")

        # Approve spec -> executing -> coder -> per-file code review -> human_review
        client.post(f"/api/v1/stories/{story['id']}/approve", json={"by": "tester"})

        deadline = time.time() + 30
        while time.time() < deadline:
            cur = client.get(f"/api/v1/stories/{story['id']}").json()
            if cur["status"] in ("human_review", "failed"):
                break
            time.sleep(0.05)
        assert cur["status"] == "human_review", cur.get("error")

        # Verify the AI review result
        detail = client.get(f"/api/v1/stories/{story['id']}").json()
        assert detail["ai_verdict"] == "approved"
        assert detail["ai_review"] is not None

        # AC3 check: the verdict references content from the last file
        assert marker_final in detail["ai_review"]

        # one prompt per file, each with only that file's whole diff
        per_file = [p for p in turns if p.startswith("=== CODE REVIEW REQUEST (file ")]
        assert [p.splitlines()[0] for p in per_file] == [
            "=== CODE REVIEW REQUEST (file 1/2: part1.py) ===",
            "=== CODE REVIEW REQUEST (file 2/2: part2.py) ===",
        ]
        assert "A = 1" in per_file[0] and marker_final not in per_file[0]
        assert marker_final in per_file[1] and "A = 1" not in per_file[1]
        assert "- part1.py" in per_file[1] and "- part2.py" in per_file[0]
        assert sum(p.startswith("=== CODE REVIEW SUMMARY ===") for p in turns) == 1
        assert not any("not shown" in p or "truncated" in p for p in turns)
        # the verdict turn's request carries the header and no diff
        review = gateway.review_prompt
        assert review.startswith("=== CODE REVIEW REQUEST ===")
        assert "diff --git" not in review and marker_final not in review
        assert detail["verify_result"]["attempts"] == 2
        assert cli_prompts(log, "code") and cli_prompts(log, "fix")
        assert all(
            p.startswith(("=== SPEC REQUEST", "=== AI REVIEW REQUEST", "=== CODE REVIEW REQUEST"))
            for p in gateway.prompts
        )
