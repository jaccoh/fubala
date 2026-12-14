"""CI pod and secret names must be unique per attempt (a rerun keeps the run_id)."""

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".gitea" / "workflows"
FILES = {"ci.yml": "test", "test-postgres.yml": "test-postgres"}


def check_unique(text: str, job: str = "test") -> list[str]:
    steps = yaml.safe_load(text)["jobs"][job]["steps"]
    script = "\n".join(s.get("run", "") for s in steps)
    problems = []
    for var in ("POD", "SECRET"):
        m = re.search(rf"^\s*{var}=(.*)$", script, re.M)
        if not m:
            problems.append(f"{var} is not assigned")
        elif "gitea.run_id" not in m.group(1) or "${ATTEMPT}" not in m.group(1):
            problems.append(f"{var} lacks gitea.run_id and ${{ATTEMPT}}: {m.group(1)}")
    attempt = re.search(r"^\s*ATTEMPT=(.*)$", script, re.M)
    if not attempt or "/dev/urandom" not in attempt.group(1):
        problems.append("ATTEMPT is not assigned from /dev/urandom")
    return problems


def test_real_workflows_are_unique_per_attempt():
    for name, job in FILES.items():
        assert check_unique((WORKFLOWS / name).read_text(), job) == [], name


def test_removing_the_suffix_is_detected():
    for name, job in FILES.items():
        text = (WORKFLOWS / name).read_text().replace("-${ATTEMPT}", "")
        assert check_unique(text, job), name
