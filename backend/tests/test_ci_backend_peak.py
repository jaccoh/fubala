"""Guard for the backend peak-memory measurement in .gitea/workflows/ci.yml
(CI backend container OOMKilled at 4Gi): both backend containers print
BACKEND_PEAK_MB and keep pytest's exit code, both jobs write a
`backend peak:` summary line, and the pod-spec heredocs are unquoted, so
every `$` added in them must be escaped."""

from __future__ import annotations

import re
from pathlib import Path

CI = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
TEXT = CI.read_text()


def heredocs() -> list[str]:
    return re.findall(r"<<YAML\n(.*?)\n\s*YAML\n", TEXT, flags=re.S)


def test_two_pod_specs():
    assert len(heredocs()) == 2


def test_backend_containers_print_peak_and_keep_exit_code():
    for body in heredocs():
        assert "/sys/fs/cgroup/memory.peak" in body
        assert 'echo "BACKEND_PEAK_MB=\\$((' in body
        assert 'echo "BACKEND_PEAK_MB=unknown"' in body
        assert "RC=\\$?" in body
        assert re.search(r'exit \\\$RC|exit "\\\$RC"', body)


def test_no_unescaped_dollar_in_new_heredoc_lines():
    # The only unescaped `$` allowed are the pre-existing runner expansions
    # (`${...}` interpolations); the peak block must contain none.
    for body in heredocs():
        start = body.index("set +e")
        end = body.index("RC", body.index("BACKEND_PEAK_MB=unknown"))
        block = body[start:end]
        assert not re.search(r"(?<!\\)\$", block), block


def test_periodic_peak_loop_in_both_heredocs():
    for body in heredocs():
        start = body.index("PEAK_PID=")
        loop = body[body.rindex("(\n", 0, start) : start]
        assert "sleep 30" in loop and "BACKEND_PEAK_MB=" in loop
        assert not re.search(r"(?<!\\)\$", loop), loop
        assert body.index("PEAK_PID=") < body.index("uv run pytest")
        assert re.search(r"kill \\\$PEAK_PID", body[body.index("RC=") :])


def test_summary_lines_for_both_jobs():
    assert TEXT.count('peak_summary "${POD}" backend /tmp/test-backend.log') == 2
    assert TEXT.count('peak_summary "${POD}" land /tmp/land.log') == 2
    assert "backend peak: OOMKilled at 6144 MiB" in TEXT
    assert "backend peak: ${N:-unknown} MiB of 6144" in TEXT
    grep_lines = [ln for ln in TEXT.splitlines() if "BACKEND_PEAK_MB=[" in ln]
    assert grep_lines and all("|| true" in ln for ln in grep_lines)
