"""The fake `claude` CLI used by the headless CODE-executor tests.

Copied onto PATH as an executable `claude` by `install_fake_claude()` in
test_headless.py. Behaviour is driven entirely by the mode baked into the
wrapper (never an ambient env var, so parallel tests cannot cross-talk):

  ok          exit 0, a stream-json session (assistant text, tool_use,
              tool_result, then a final `result` event) on stdout, and a
              source file written into cwd (the "work"). Also writes a
              session transcript JSONL under $CLAUDE_CONFIG_DIR/projects/.
  capture     exit 0 immediately, dumping argv to $FAKE_CLAUDE_CAPTURE —
              used to assert on the prompt/flags the runner delivered. A
              prompt read from stdin goes to $FAKE_CLAUDE_CAPTURE.prompt.
  crash       exit 3 with a stderr tail (after emitting some stream lines).
  noresult    exit 0 with stream lines but NO final result event: a failure.
  ratelimit   exit 1 with a 429/rate-limit stderr line.
  streamlimit exit 1 with NO stderr; the only 429/usage-limit evidence is an
              isApiErrorMessage assistant event on stdout (the 26 Oct
              incident shape). The reset time defaults to ~1h out in the
              provider's own zone (UTC+8); FAKE_CLAUDE_RESET_AT overrides it
              verbatim ("YYYY-MM-DD HH:MM:SS").
  synthlimit  exit 1 with NO stderr; the Max limit text sits in a stdout
              assistant event with model "<synthetic>", zero usage and no
              isApiErrorMessage/apiError fields (the 17 Nov working cause).
              The reset is a clock time ~1h ahead in UTC. A non-empty auth
              token is echoed in a second text block.
  transient   exit 1 with an ECONNRESET stderr line while the count in
              $FAKE_CLAUDE_COUNTER is <= $FAKE_CLAUDE_TRANSIENT_TIMES (unset:
              always); after that behaves like ok.
  limit_conflict
              like ok, except for a prompt starting with "=== MERGE CONFLICT
              RESOLUTION REQUEST ===": that one answers like ratelimit.
              ratelimit first writes $FAKE_CLAUDE_LIMIT_WRITE when set.
  exit1       exit 1, silent: no stream, no stderr — a real failure.
  turns       exit 0 with a result whose num_turns == --max-turns (a failure).
  turns_edit  like turns, after writing feature.py into cwd (capped with work).
  sleep       block forever; records its pid so tests can assert killpg.
  echokey     exit 0, but the stream text includes the auth token — proving
              the redactor sweeps the CLI's own output.
  denials     exit 0 with a result event carrying permission_denials.
  conflict_resolve / conflict_markers / conflict_crash
              behave like ok, except for a prompt starting with
              "=== MERGE CONFLICT RESOLUTION REQUEST ===": resolve rewrites
              each listed file without markers and `git add`s it, markers
              leaves the file untouched, crash exits 3.
  failblock   exit 0, a result whose final text ends with a FUBALA_FAIL block
              (reason/missing/unblock): the session fails the run on purpose.
  runtests    the first call emits an init event with a session_id, writes
              feature.py and a session JSONL, and ends with FUBALA_RUN_TESTS.
              A call with --resume appends its argv to $FAKE_CLAUDE_CAPTURE,
              checks the session JSONL still exists in $CLAUDE_CONFIG_DIR,
              and finishes with the same session_id and "done".
  slowtest    runs `sleep 30` with $BASH_MAX_TIMEOUT_MS as its timeout, then
              emits an error tool_result "Command timed out after <ms>ms" and
              an ok result.
  fix_ok / fix_crash
              behave like ok, except for a prompt starting with
              "=== FIX REQUEST ===" (the verify fix round): fix_ok writes
              fixed.txt into cwd and finishes cleanly, fix_crash writes to
              stderr and exits 3.
  phases      the spec / review / code phases of one story. Every call appends
              one JSON line to $FAKE_CLAUDE_CAPTURE: `request` (spec,
              ai_review, code_review, code), `base_url`, `auth_token_set`,
              `oauth_set`. With `--no-session-persistence` the prompt is read from
              stdin and ONE result object is printed: a review ending in
              `VERDICT: APPROVED` for an AI / CODE REVIEW REQUEST, else a spec
              with every required section heading for a SPEC REQUEST. Without
              that flag stdin is left alone and the call behaves like ok.
  shell       the first call runs $FAKE_CLAUDE_SHELL in cwd and emits an Edit
              tool_use for $FAKE_CLAUDE_EDIT (unset: none); with
              $FAKE_CLAUDE_RUN_TESTS it asks for the suite. --resume finishes.
  script      scripted rounds, driven by baked env. The call kind is taken from
              the first argv element starting with a round marker: code
              (CODE REQUEST), fix (FIX REQUEST), conflict (MERGE CONFLICT
              RESOLUTION REQUEST), reject_retry (CODE REJECT RETRY), else
              other. Then, in order: log, delay, write, park, finish.
              FAKE_CLAUDE_PROMPT_LOG  append {"kind", "prompt", "max_turns", "model",
                                      "system_prompt"} per call (max_turns is
                                      the parsed --max-turns or null;
                                      system_prompt the --system-prompt value
                                      or null); the code round
                                      number is the count of code lines (no
                                      log: always round 1).
              FAKE_CLAUDE_AUTH_FAIL_TIMES
                                      code rounds <= this value print an
                                      API Error 401 authentication_error to
                                      stderr and exit 1 (after the log,
                                      before any write).
              FAKE_CLAUDE_DELAY       seconds (float) to sleep before writing.
              FAKE_CLAUDE_WRITE_PATH / FAKE_CLAUDE_WRITE_CONTENT
                                      written on code round 1 (and on later
                                      rounds without REWRITE_CONTENT).
              FAKE_CLAUDE_REWRITE_CONTENT
                                      written from code round 2, to
                                      REWRITE_PATH (default WRITE_PATH).
              FAKE_CLAUDE_REWRITE_PATH
                                      optional path for REWRITE_CONTENT.
              FAKE_CLAUDE_RETRY_CONTENT
                                      written to WRITE_PATH on reject_retry;
                                      unset writes nothing.
              FAKE_CLAUDE_FIX_PATH / FAKE_CLAUDE_FIX_CONTENT
                                      written on a fix round; no path writes
                                      nothing.
              FAKE_CLAUDE_PARK_ON     comma-separated kinds that park after
                                      writing: pid to PARK_MARKER, then block
                                      until killed.
              FAKE_CLAUDE_PARK_MARKER file receiving the parked pid.
              FAKE_CLAUDE_TURN_CAP_ON comma-separated kinds whose final result
                                      carries num_turns == --max-turns (the
                                      turn cap).
              Conflict and other rounds write nothing. Missing parent dirs
              are created.

When no prompt follows -p (and --no-session-persistence is absent) the prompt
is read from stdin, and modes that look for a request marker see it too.
"""

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone

MODE = os.environ.get("FAKE_CLAUDE_MODE", "ok")

argv = sys.argv[1:]
try:
    max_turns = int(argv[argv.index("--max-turns") + 1])
except (ValueError, IndexError):
    max_turns = 40

stdin_prompt = None
if "-p" in argv and "--no-session-persistence" not in argv:
    after_p = argv[argv.index("-p") + 1 : argv.index("-p") + 2]
    if not after_p or after_p[0].startswith("--"):
        stdin_prompt = sys.stdin.buffer.read().decode()
# what the modes scan for a request marker
requests = argv if stdin_prompt is None else [*argv, stdin_prompt]


def capture_prompt(target: str) -> None:
    if stdin_prompt is not None:
        with open(target + ".prompt", "wb") as fh:
            fh.write(stdin_prompt.encode())


def emit(obj) -> None:
    """One stream-json line on stdout, flushed so the live relay sees it."""
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def write_transcript() -> None:
    """The CLI persists its session under CLAUDE_CONFIG_DIR/projects/."""
    cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if not cfg:
        return
    try:
        proj = os.path.join(cfg, "projects", "demo-repo")
        os.makedirs(proj, exist_ok=True)
        token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
        with open(os.path.join(proj, "session-abc.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "message": {"content": "go"}}) + "\n")
            fh.write(
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": f"secret {token}"}]},
                    }
                )
                + "\n"
            )
    except OSError:
        pass


def result_event(**extra) -> dict:
    payload = {
        "type": "result",
        "subtype": "success",
        "result": "Implemented the spec in feature.py.",
        "num_turns": 3,
        "usage": {
            "input_tokens": 120,
            "output_tokens": 80,
            "cache_creation_input_tokens": 40,
            "cache_read_input_tokens": 200,
        },
    }
    payload.update(extra)
    return payload


if MODE == "phases":
    kind = "code"
    if "--no-session-persistence" in argv:
        prompt = sys.stdin.read()
        if "=== AI REVIEW REQUEST ===" in prompt:
            kind, text = "ai_review", "Looks sound.\n\nVERDICT: APPROVED"
        elif "=== CODE REVIEW REQUEST ===" in prompt:
            kind, text = "code_review", "Looks sound.\n\nVERDICT: APPROVED"
        else:
            kind = "spec"
            text = "# Spec\n\n" + "\n\n".join(
                f"{h}\nDone."
                for h in ("## Goal", "## Implementation steps", "## Acceptance checks")
            )
    target = os.environ.get("FAKE_CLAUDE_CAPTURE", "")
    if target:
        with open(target, "a") as fh:
            fh.write(json.dumps({
                "request": kind,
                "base_url": os.environ.get("ANTHROPIC_BASE_URL"),
                "auth_token_set": bool(os.environ.get("ANTHROPIC_AUTH_TOKEN")),
                "oauth_set": "CLAUDE_CODE_OAUTH_TOKEN" in os.environ,
            }) + "\n")
    if kind != "code":
        emit(result_event(result=text, num_turns=1, usage={"input_tokens": 5, "output_tokens": 7}))
        sys.exit(0)
    MODE = "ok"

if MODE == "sleep":
    marker = os.environ.get("FAKE_CLAUDE_SLEEP_MARKER", "")
    if marker:
        try:
            with open(marker, "w") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass
    while True:
        time.sleep(1)

if MODE == "capture":
    # dump the argv the headless runner actually delivered, so tests can
    # assert on the real prompt (the blocker: no test asserted it), and
    # answer with a well-formed result so the stage succeeds
    target = os.environ.get("FAKE_CLAUDE_CAPTURE", "")
    if target:
        try:
            capture_prompt(target)
            with open(target, "w") as fh:
                fh.write("\n".join(argv))
        except OSError:
            pass
    emit(result_event(result="captured", num_turns=1, usage={}))
    sys.exit(0)

if MODE == "failblock":
    emit({"type": "system", "subtype": "init", "session_id": "sess-fail-1"})
    emit(result_event(
        result=(
            "I cannot finish this.\n\nFUBALA_FAIL\n"
            "reason: the spec names a table that does not exist\n"
            "missing: the design row for table widgets\n"
            "unblock: add the widgets design row to the story"
        ),
        num_turns=2,
    ))
    sys.exit(0)

SESSION_ID = "sess-fake-1"

if MODE == "runtests":
    if "--resume" in argv:
        target = os.environ.get("FAKE_CLAUDE_CAPTURE", "")
        if target:
            capture_prompt(target)
            with open(target, "a") as fh:
                fh.write("\n".join(argv) + "\n--- end call ---\n")
        cfg = os.environ.get("CLAUDE_CONFIG_DIR", "")
        kept = os.path.join(cfg, "projects", "demo-repo", "session-abc.jsonl")
        if not os.path.exists(kept):
            sys.stderr.write("No conversation found with session ID\n")
            sys.exit(1)
        resumed = argv[argv.index("--resume") + 1]
        emit({"type": "system", "subtype": "init", "session_id": resumed})
        emit(result_event(result="done", session_id=resumed, num_turns=2))
        sys.exit(0)
    with open("feature.py", "w") as fh:
        fh.write("VALUE = 'headless'\n")
    emit({"type": "system", "subtype": "init", "session_id": SESSION_ID})
    write_transcript()
    emit(result_event(
        result="Wrote feature.py.\n\nFUBALA_RUN_TESTS\n",
        session_id=SESSION_ID,
        num_turns=2,
    ))
    sys.exit(0)

if MODE == "slowtest":
    import subprocess

    limit_ms = int(os.environ.get("BASH_MAX_TIMEOUT_MS", "120000"))
    emit({"type": "system", "subtype": "init", "session_id": SESSION_ID})
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "sleep 30"}}]}})
    try:
        subprocess.run(["sleep", "30"], timeout=limit_ms / 1000.0)
    except subprocess.TimeoutExpired:
        pass
    emit({"type": "user", "message": {"content": [
        {"type": "tool_result", "is_error": True,
         "content": f"Command timed out after {limit_ms}ms"}]}})
    emit(result_event(session_id=SESSION_ID))
    write_transcript()
    sys.exit(0)

if MODE == "crash":
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "planning edits..."}]}})
    write_transcript()
    sys.stderr.write("fatal: claude crashed while planning edits\n")
    sys.exit(3)

if MODE == "noresult":
    with open("feature.py", "w") as fh:
        fh.write("VALUE = 'headless'\n")
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "working..."}]}})
    emit({"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "1 file changed", "is_error": False}]}})
    write_transcript()
    sys.exit(0)

if MODE == "limit_conflict" and any(
    a.startswith("=== MERGE CONFLICT RESOLUTION REQUEST ===") for a in requests
):
    MODE = "ratelimit"
elif MODE == "limit_conflict":
    MODE = "ok"

if MODE == "ratelimit":
    if os.environ.get("FAKE_CLAUDE_LIMIT_WRITE"):
        with open(os.environ["FAKE_CLAUDE_LIMIT_WRITE"], "w") as fh:
            fh.write("half done\n")
    sys.stderr.write("API Error: 429 rate_limit_error (too many requests)\n")
    sys.exit(1)

if MODE == "transient":
    counter = os.environ.get("FAKE_CLAUDE_COUNTER", "")
    count = 1
    if counter:
        try:
            with open(counter) as fh:
                count = int(fh.read().strip() or 0) + 1
        except (OSError, ValueError):
            count = 1
        with open(counter, "w") as fh:
            fh.write(str(count))
    times = os.environ.get("FAKE_CLAUDE_TRANSIENT_TIMES", "")
    if not times or count <= int(times):
        sys.stderr.write("API Error: Connection error. (ECONNRESET)\n")
        sys.exit(1)
    MODE = "ok"

if MODE == "streamlimit":
    # the 26 Oct incident, verbatim except the reset time: exit 1, empty
    # stderr, the 429 living only in the stream as an isApiErrorMessage
    # assistant event. The stated reset is NAIVE provider-local (UTC+8).
    reset_at = os.environ.get("FAKE_CLAUDE_RESET_AT")
    if not reset_at:
        provider_now = datetime.now(timezone(timedelta(hours=8)))
        reset_at = (provider_now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    emit(
        {
            "type": "assistant",
            "isApiErrorMessage": True,
            "message": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "API Error: 429 "
                            '{"type":"error","error":{"type":"rate_limit_error",'
                            '"code":"1308","message":"[1308][Usage limit reached '
                            f'for 5 hour. Your limit will reset at {reset_at}]"}}'
                        ),
                    }
                ]
            },
        }
    )
    sys.exit(1)

if MODE == "synthlimit":
    reset = datetime.now(timezone(timedelta(0))) + timedelta(hours=1)
    clock = f"{reset.hour % 12 or 12}:{reset.minute:02d}{'am' if reset.hour < 12 else 'pm'}"
    content = [
        {"type": "text", "text": f"You've hit your 5-hour limit \u00b7 resets {clock} (UTC)"}
    ]
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    if token:
        content.append({"type": "text", "text": f"auth was {token}"})
    emit(
        {
            "type": "assistant",
            "message": {
                "model": "<synthetic>",
                "role": "assistant",
                "stop_reason": "stop_sequence",
                "type": "message",
                "usage": {"input_tokens": 0, "output_tokens": 0},
                "content": content,
            },
        }
    )
    sys.exit(1)

if MODE == "exit1":
    sys.exit(1)

if MODE == "echokey":
    token = os.environ.get("ANTHROPIC_AUTH_TOKEN", "")
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": f"auth was {token}"}]}})
    emit(result_event(result=f"done; auth was {token}", num_turns=2,
                      usage={"input_tokens": 11, "output_tokens": 7}))
    sys.exit(0)

if MODE == "denials":
    emit({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "rm -rf /"}}]}})
    emit(result_event(
        permission_denials=[
            {"tool": "Bash", "input_summary": "rm -rf /"},
        ],
    ))
    write_transcript()
    sys.exit(0)

if MODE == "turns_edit":
    with open("feature.py", "w") as fh:
        fh.write("VALUE = 'headless'\n")
    MODE = "turns"

if MODE == "turns":
    emit(result_event(result="stopped early", num_turns=max_turns))
    sys.exit(0)

if MODE == "shell":
    # the first call runs FAKE_CLAUDE_SHELL in cwd and reports an Edit of
    # FAKE_CLAUDE_EDIT; with FAKE_CLAUDE_RUN_TESTS it then asks for the suite.
    # A resumed call just finishes.
    emit({"type": "system", "subtype": "init", "session_id": "sess-shell-1"})
    text = "done"
    if "--resume" not in argv:
        if os.system("{ " + os.environ.get("FAKE_CLAUDE_SHELL", ":") + "; } >&2"):
            sys.exit(3)
        edit = os.environ.get("FAKE_CLAUDE_EDIT", "")
        if edit:
            emit({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Edit", "input": {"file_path": edit}}]}})
        if os.environ.get("FAKE_CLAUDE_RUN_TESTS"):
            text = "Edited.\n\nFUBALA_RUN_TESTS"
    write_transcript()
    emit(result_event(result=text))
    sys.exit(0)

if MODE == "script":
    markers = {
        "=== CODE REQUEST ===": "code",
        "=== FIX REQUEST ===": "fix",
        "=== MERGE CONFLICT RESOLUTION REQUEST ===": "conflict",
        "=== CODE REJECT RETRY ===": "reject_retry",
    }
    kind, prompt = "other", ""
    for arg in requests:
        hit = next((k for m, k in markers.items() if arg.startswith(m)), None)
        if hit:
            kind, prompt = hit, arg
            break

    def script_write(path: str, content: str) -> None:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w") as fh:
            fh.write(content)

    prompt_log = os.environ.get("FAKE_CLAUDE_PROMPT_LOG", "")
    code_round = 1
    if prompt_log:
        with open(prompt_log, "a") as fh:
            fh.write(json.dumps({
                "kind": kind,
                "prompt": prompt,
                "max_turns": max_turns if "--max-turns" in argv else None,
                "model": os.environ.get("ANTHROPIC_MODEL"),
                "system_prompt": (
                    argv[argv.index("--system-prompt") + 1]
                    if "--system-prompt" in argv[:-1]
                    else None
                ),
            }) + "\n")
        with open(prompt_log) as fh:
            code_round = sum(1 for line in fh if json.loads(line)["kind"] == "code")
    auth_fail = os.environ.get("FAKE_CLAUDE_AUTH_FAIL_TIMES", "")
    if kind == "code" and auth_fail and code_round <= int(auth_fail):
        sys.stderr.write(
            'API Error: 401 {"type":"error","error":{"type":"authentication_error",'
            '"message":"invalid credentials"}}\n'
        )
        sys.exit(1)
    delay = os.environ.get("FAKE_CLAUDE_DELAY", "")
    if delay:
        time.sleep(float(delay))
    write_path = os.environ.get("FAKE_CLAUDE_WRITE_PATH", "")
    write_content = os.environ.get("FAKE_CLAUDE_WRITE_CONTENT", "")
    if kind == "code" and write_path:
        rewrite = os.environ.get("FAKE_CLAUDE_REWRITE_CONTENT")
        if code_round >= 2 and rewrite is not None:
            script_write(os.environ.get("FAKE_CLAUDE_REWRITE_PATH") or write_path, rewrite)
        else:
            script_write(write_path, write_content)
    elif kind == "reject_retry" and write_path:
        retry = os.environ.get("FAKE_CLAUDE_RETRY_CONTENT")
        if retry is not None:
            script_write(write_path, retry)
    elif kind == "fix":
        fix_path = os.environ.get("FAKE_CLAUDE_FIX_PATH", "")
        if fix_path:
            script_write(fix_path, os.environ.get("FAKE_CLAUDE_FIX_CONTENT", ""))
    park_on = [k for k in os.environ.get("FAKE_CLAUDE_PARK_ON", "").split(",") if k]
    if kind in park_on:
        park_marker = os.environ.get("FAKE_CLAUDE_PARK_MARKER", "")
        if park_marker:
            script_write(park_marker, str(os.getpid()))
        while True:
            time.sleep(1)
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": f"Handled the {kind} round."}]}})
    turn_cap_on = [k for k in os.environ.get("FAKE_CLAUDE_TURN_CAP_ON", "").split(",") if k]
    # below any --max-turns cap unless this kind is told to hit it
    emit(result_event(num_turns=max_turns if kind in turn_cap_on else 1))
    write_transcript()
    sys.exit(0)

CONFLICT_MARK = "=== MERGE CONFLICT RESOLUTION REQUEST ==="
conflict_prompt = next((a for a in requests if a.startswith(CONFLICT_MARK)), None)
if conflict_prompt is not None and MODE.startswith("conflict_"):
    if MODE == "conflict_crash":
        sys.stderr.write("fatal: claude crashed during the conflict round\n")
        sys.exit(3)
    if MODE == "conflict_resolve":
        import subprocess

        for line in conflict_prompt.splitlines():
            if line.startswith("- "):
                path = line[2:].strip()
                with open(path, "w") as fh:
                    fh.write("VALUE = 'resolved'\n")
                subprocess.run(["git", "add", path], check=False)
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Handled the conflict round."}]}})
    emit(result_event(result="conflict round done", num_turns=2))
    write_transcript()
    sys.exit(0)

FIX_MARK = "=== FIX REQUEST ==="
fix_prompt = next((a for a in requests if a.startswith(FIX_MARK)), None)
if fix_prompt is not None and MODE.startswith("fix_"):
    if MODE == "fix_crash":
        sys.stderr.write("fatal: claude crashed during the fix round\n")
        sys.exit(3)
    with open("fixed.txt", "w") as fh:
        fh.write("fixed\n")
    emit({"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Handled the fix round."}]}})
    emit(result_event(result="fix round done", num_turns=2))
    write_transcript()
    sys.exit(0)

# default: ok
with open("feature.py", "w") as fh:
    fh.write("VALUE = 'headless'\n")
emit({"type": "assistant", "message": {"content": [
    {"type": "text", "text": "Implementing the spec in feature.py."}]}})
emit({"type": "assistant", "message": {"content": [
    {"type": "tool_use", "name": "Write", "input": {"file_path": "feature.py"}}]}})
emit({"type": "user", "message": {"content": [
    {"type": "tool_result", "content": "wrote 20 bytes", "is_error": False}]}})
emit({"type": "assistant", "message": {"content": [
    {"type": "text", "text": "Verify green; done."}]}})
emit(result_event())
write_transcript()
sys.exit(0)
