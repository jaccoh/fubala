#!/usr/bin/env python3
"""Claude Code SessionStart hook: print the Fubala memory start pack.

Reads FUBALA_API_URL (default http://localhost:8000/api/v1) and FUBALA_API_TOKEN
from the environment. The last good pack is saved under
${XDG_CACHE_HOME:-~/.cache}/fubala/ and printed when Fubala cannot be reached.
Always exits 0. Python 3.9+, standard library only. Setup: docs/INSTALL.md.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEADLINE_SECONDS = 5
BUDGET = 2000


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the token on to the redirect target."""

    def redirect_request(self, *args, **kwargs):
        return None


def git(*args):
    try:
        run = subprocess.run(["git", "rev-parse", *args], capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return ""
    return os.fsdecode(run.stdout).rstrip("\r\n") if run.returncode == 0 else ""


def project_name():
    """Folder name of the main checkout, also from a linked worktree; "" outside git."""
    common = git("--git-common-dir")
    if not common:
        return ""
    common = Path(common).resolve()
    if common.name == ".git":
        return common.parent.name
    top = git("--show-toplevel")  # submodule or separate git directory
    return Path(top).name if top else ""


def fetch(address, state):
    """Fill `state` with the project, then with the pack or the failure reason."""
    try:
        project = state["project"] = project_name()
        query = {"budget": BUDGET}
        if project:
            query["project"] = project
        request = urllib.request.Request(f"{address}/memory/pack?{urllib.parse.urlencode(query)}")
        token = os.environ.get("FUBALA_API_TOKEN", "").strip()
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(request, timeout=DEADLINE_SECONDS) as response:
            status, body = response.status, response.read()
        state["reason"] = f"HTTP {status}"
        if status == 200:
            pack = json.loads(body)["pack"]
            if isinstance(pack, str) and pack.strip():
                state["pack"] = pack
    except urllib.error.HTTPError as error:
        state["reason"] = f"HTTP {error.code}"
    except BaseException:
        pass  # never print exception text: it can contain the token


def cache_file(address, project):
    root = Path(os.environ.get("XDG_CACHE_HOME") or "~/.cache").expanduser()
    key = f"{address}\0{project}".encode("utf-8", "surrogateescape")
    name = re.sub(r"[^A-Za-z0-9_-]", "_", project)[:40] or "general"
    return root / "fubala" / f"{name}-{hashlib.sha256(key).hexdigest()[:16]}.md"


def save(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    handle, temporary = tempfile.mkstemp(dir=path.parent)  # created 0600
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write(data):
    sys.stdout.buffer.write(data.rstrip(b"\n") + b"\n")
    sys.stdout.buffer.flush()


def main():
    deadline = time.monotonic() + DEADLINE_SECONDS
    address = os.environ.get("FUBALA_API_URL", "http://localhost:8000/api/v1").rstrip("/")
    state = {"project": "", "reason": "unreachable"}
    # A socket timeout does not bound DNS or a slowly dripping answer; this does.
    worker = threading.Thread(target=fetch, args=(address, state), daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    pack, reason = state.get("pack"), state["reason"]
    if worker.is_alive():
        pack, reason = None, "unreachable"
    path = cache_file(address, state["project"])
    if pack:
        data = pack.encode("utf-8", "replace")
        write(data)
        save(path, data)
        return
    try:
        copy = path.read_bytes()
        saved = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        write(f"Fubala memory: {reason}, no saved copy. Call get_start_pack.".encode())
        return
    header = f"Fubala memory: {reason}. Saved copy of {saved:%Y-%m-%d %H:%M} UTC:\n"
    write(header.encode() + copy)


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        pass  # a session start is never blocked, and nothing may leak
    os._exit(0)  # do not wait for a request that is still running
