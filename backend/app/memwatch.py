"""Log one line when the server process nears its cgroup memory limit."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

STATUS_PATH = Path("/proc/self/status")
LIMIT_PATH = Path("/sys/fs/cgroup/memory.max")
CHECK_INTERVAL_S = 60.0
WARN_FRACTION = 0.6
WARN_EVERY_S = 3600.0


def check_memory(
    last_warned: float | None,
    now: float,
    status_path: Path = STATUS_PATH,
    limit_path: Path = LIMIT_PATH,
) -> float | None:
    """Warn above WARN_FRACTION, at most once per WARN_EVERY_S; returns when
    the last warning was. Silent without the files or a numeric limit."""
    try:
        limit = int(limit_path.read_text().strip())  # "max" raises
        rss = next(
            int(line.split()[1]) * 1024
            for line in status_path.read_text().splitlines()
            if line.startswith("VmRSS:")
        )
    except (OSError, ValueError, IndexError, StopIteration):
        return last_warned
    if limit <= 0 or rss <= limit * WARN_FRACTION:
        return last_warned
    if last_warned is not None and now - last_warned < WARN_EVERY_S:
        return last_warned
    log.warning(
        "memory high: RSS %d MB of the %d MB cgroup limit (%d%%)",
        rss // 2**20,
        limit // 2**20,
        rss * 100 // limit,
    )
    return now


async def watch_memory() -> None:
    last_warned: float | None = None
    while True:
        try:
            last_warned = check_memory(last_warned, time.monotonic())
        except Exception:  # noqa: BLE001 - a watcher must never end the app
            log.exception("memory check failed")
        await asyncio.sleep(CHECK_INTERVAL_S)
