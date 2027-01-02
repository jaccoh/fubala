"""The code reviewer gets the whole diff, per file when large, and must list
the files it opened.

Up to `DIFF_CHUNK_SIZE` the diff goes whole in one prompt; above it every file
gets its own turn (never cut) plus one summary turn. An approval whose
`FILES OPENED` lines leave out a changed file is `incomplete`, naming the file.
"""

from __future__ import annotations

from test_review_session import CHECKLIST, MUTATION, _block, _incomplete, _run, _setup, _state

from app import review_evidence, workspaces
from app.db import session_scope
from app.models import Story, StoryGate, StoryStatus
from app.providers import Delta, Usage
from app.runner import DIFF_CHUNK_SIZE, split_diff_files

FILE_DIFF_HEAD = "## Diff (unified, vs base; this file only, whole)\n"
CHANGED = ["calc.py", "check.py", "tests/test_calc.py"]


class FilesGW:
    """Answers each inspect turn with `FILES OPENED: <opened(prompt)>`, the
    summary (or the single prompt) with the MUTATIONS block, then approves."""

    def __init__(self, opened=review_evidence.diff_paths):
        self.opened = opened
        self.prompts: list[str] = []
        self.verdict_messages: list[dict] = []

    async def stream_chat(self, *, model, messages, tools=None, max_output_tokens=None, **kw):
        last = messages[-1]["content"]
        self.prompts.append(last)
        if last.startswith("=== REVIEW EVIDENCE"):
            self.verdict_messages = messages
            yield Delta(text=CHECKLIST + "VERDICT: APPROVED")
        elif last.startswith("=== CODE REVIEW REQUEST ("):
            assert len(messages) == 2  # independent turn: system plus this prompt
            yield Delta(text="Read it.\nFILES OPENED: " + ", ".join(self.opened(last)))
        elif last.startswith("=== CODE REVIEW SUMMARY ==="):
            yield Delta(text="Summary.\n\n" + _block(MUTATION))
        else:
            assert last.startswith("=== CODE REVIEW REQUEST ===")
            opened = self.opened(last)
            line = "FILES OPENED: " + ", ".join(opened) + "\n" if opened is not None else ""
            yield Delta(text=f"Read it.\n{line}\n" + _block(MUTATION))
        yield Usage(prompt_tokens=1, completion_tokens=1)

    def file_prompts(self) -> list[str]:
        return [p for p in self.prompts if p.startswith("=== CODE REVIEW REQUEST (")]


def _full_diff(r, tmp_path) -> str:
    with session_scope(r.engine) as db:
        base = db.get(Story, "s1").base_ref
    return workspaces.diff(str(tmp_path / "project"), "s1", base, max_chars=None)


def _shown_diff(prompt: str) -> str:
    head = FILE_DIFF_HEAD.replace("this file only", "these files")
    body = prompt.partition(FILE_DIFF_HEAD if FILE_DIFF_HEAD in prompt else head)[2]
    return body.rpartition("\n## Your turn\n")[0]


def test_split_diff_files_keeps_every_file_whole():
    files = [
        f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n" + f"+line {i}\n" * 40
        for i in range(3)
    ]
    assert split_diff_files("".join(files)) == files
    # text before the first header goes with the first file
    parts = split_diff_files("preamble\n" + "".join(files))
    assert parts == ["preamble\n" + files[0], *files[1:]]
    assert split_diff_files("") == [] and split_diff_files("no header\n") == ["no header\n"]
    # a `diff --git ` inside a line is not a file boundary
    inner = files[0] + "+x = 'diff --git a/n b/n'\n"
    assert split_diff_files(inner) == [inner]


def test_diff_over_the_old_cap_reaches_the_prompts_complete(tmp_path, monkeypatch):
    gw = FilesGW()
    r, wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    marker = "MARKER_PAST_THE_OLD_CAP_41C9"
    (wt / "big.py").write_text("X = 'xxxxxxxxxxxxxxxxxxxx'\n" * 3000 + f"Y = '{marker}'\n")
    diff = _full_diff(r, tmp_path)
    assert len(diff) > 60_000 and DIFF_CHUNK_SIZE == 60_000
    _run(r)
    prompts = gw.file_prompts()
    assert "".join(_shown_diff(p) for p in prompts) == diff
    assert sum(marker in p for p in gw.prompts) == 1
    for p in gw.prompts:
        assert "truncated" not in p and "not shown" not in p
    assert _state(r)[1] == "approved", _state(r)[2]


def test_large_diff_is_one_prompt_per_file_plus_a_summary(tmp_path, monkeypatch):
    monkeypatch.setattr("app.runner.DIFF_CHUNK_SIZE", 100)
    gw = FilesGW()
    r, _wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    diff = _full_diff(r, tmp_path)
    files = split_diff_files(diff)
    assert [review_evidence.diff_paths(f) for f in files] == [[p] for p in CHANGED]
    assert "".join(files) == diff
    _run(r)
    status, verdict, review, _e, _n = _state(r)
    assert (status, verdict) == (StoryStatus.HUMAN_REVIEW, "approved"), review

    prompts = gw.file_prompts()
    assert [p.splitlines()[0] for p in prompts] == [
        f"=== CODE REVIEW REQUEST (file {k}/3: {path}) ===" for k, path in enumerate(CHANGED, 1)
    ]
    summaries = [p for p in gw.prompts if p.startswith("=== CODE REVIEW SUMMARY ===")]
    assert len(summaries) == 1
    for k, file_diff in enumerate(files):
        # each file's diff is in its own prompt, whole, and in no other one
        assert _shown_diff(prompts[k]) == file_diff
        assert [file_diff in p for p in gw.prompts].count(True) == 1
    for p in [*prompts, *summaries]:
        assert all(f"- {path}" in p for path in CHANGED)  # the full changed-files list
    assert summaries[0].count("FILES OPENED:") == 3 and "diff --git" not in summaries[0]
    # phase C: the header and the joined notes, no diff anywhere
    assert [m["role"] for m in gw.verdict_messages] == ["system", "user", "assistant", "user"]
    assert not any("diff --git" in m["content"] for m in gw.verdict_messages)
    notes = gw.verdict_messages[2]["content"]
    assert notes.count("FILES OPENED:") == 3 and notes.rstrip().endswith("```")
    assert notes in review


def test_diff_up_to_the_threshold_is_one_prompt_with_the_full_diff(tmp_path, monkeypatch):
    gw = FilesGW()
    r, _wt = _setup(tmp_path, monkeypatch, gw=gw, gate=StoryGate.HUMAN)
    diff = _full_diff(r, tmp_path)
    _run(r)
    assert [p.splitlines()[0] for p in gw.prompts] == [
        "=== CODE REVIEW REQUEST ===", "=== REVIEW EVIDENCE ===",
    ]
    assert diff in gw.prompts[0]
    assert _state(r)[1] == "approved", _state(r)[2]


def test_approval_that_omits_a_changed_file_is_incomplete(tmp_path, monkeypatch):
    gw = FilesGW(opened=lambda prompt: ["calc.py", "`./tests/test_calc.py`"])
    r, _wt = _setup(tmp_path, monkeypatch, gw=gw)
    _run(r)
    _incomplete(r, "FILES OPENED omits: check.py")
    assert "Result: **incomplete** (FILES OPENED omits: check.py)" in _state(r)[2]


def test_approval_without_a_files_opened_block_is_incomplete(tmp_path, monkeypatch):
    r, _wt = _setup(tmp_path, monkeypatch, gw=FilesGW(opened=lambda prompt: None))
    _run(r)
    _incomplete(r, "no FILES OPENED block")


def test_per_file_review_missing_one_file_names_it(tmp_path, monkeypatch):
    monkeypatch.setattr("app.runner.DIFF_CHUNK_SIZE", 100)
    skip = lambda prompt: [  # noqa: E731
        p for p in review_evidence.diff_paths(prompt) if p != "check.py"
    ]
    r, _wt = _setup(tmp_path, monkeypatch, gw=FilesGW(opened=skip))
    _run(r)
    _incomplete(r, "FILES OPENED omits: check.py")


def test_parse_files_opened():
    parse = review_evidence.parse_files_opened
    assert parse("notes\nno such line") is None and parse("") is None
    assert parse("Files opened: `a.py`, ./b/c.py , a/d.py,b/e.py,\n") == {
        "a.py", "b/c.py", "d.py", "e.py",
    }
    # the union of every line; a mention inside a line is not a block
    assert parse("FILES OPENED: a.py\ntext FILES OPENED: z.py\nfiles opened: b.py") == {
        "a.py", "b.py",
    }
    assert parse("FILES OPENED:") == set()


def test_decide_files_opened():
    def ledger(**kw):
        run = review_evidence.TestRun("c", 0, ["t"])
        mut = review_evidence.MutationRun(
            review_evidence.Mutation("a.py", 1, "x", "y"), "killed", 1
        )
        return review_evidence.Ledger(test_run=run, mutations=[mut], mutations_block=True, **kw)

    flags = review_evidence.SessionFlags()
    decide = review_evidence.decide
    assert decide("approved", ledger(files_unopened=[]), flags) == ("approved", None)
    assert decide("approved", ledger(files_unopened=["a.py", "b.py"]), flags) == (
        "incomplete", "FILES OPENED omits: a.py, b.py",
    )
    assert decide("approved", ledger(), flags) == ("incomplete", "no FILES OPENED block")
    # a rejection is never downgraded
    assert decide("rejected", ledger(files_unopened=["a.py"]), flags) == ("rejected", None)
    assert decide("rejected", ledger(), flags) == ("rejected", None)
