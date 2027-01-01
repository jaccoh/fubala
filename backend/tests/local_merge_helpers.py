"""Plain helpers shared by the local merge-main test modules."""

import subprocess

SID = "s1"
BRANCH = f"fubala/{SID}"
HEAD = "a" * 40


def git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit_file(clone, name, text, push_ref):
    (clone / name).write_text(text)
    git(clone, "add", "-A")
    git(clone, "commit", "-qm", f"edit {name}")
    git(clone, "push", "-q", "origin", f"HEAD:refs/heads/{push_ref}")
