"""A failed exec on a stopped worker container is reported as such, not as an int() error."""

from __future__ import annotations

import pytest

from app import pods
from tests.test_pod_executor import FakeKube, executor, pod_env  # noqa: F401

STOPPED = ValueError(
    "invalid literal for int() with base 10: 'Internal error occurred: error executing "
    "command in container: failed to exec in container: cannot exec in a stopped container'"
)


class ReasonKube(FakeKube):
    def __init__(self, reason, gone=False):
        super().__init__()
        self.reason, self.gone = reason, gone

    def read_pod(self, name):
        if self.gone and self.exec_error:  # alive until the exec fails
            return None
        return {"phase": "Running", "node": "dev1", "terminated_reason": self.reason}


def exec_with(kube, error):
    ex = executor(kube)
    ex.prepare()
    kube.exec_error = error
    with pytest.raises(pods.PodRunLost) as info:
        ex._exec_started(["true"], None, 5.0, ())
    return str(info.value)


@pytest.mark.parametrize("reason", ["Error", "OOMKilled"])
def test_stopped_container_names_reason(reason):
    msg = exec_with(ReasonKube(reason), STOPPED)
    assert msg.startswith("worker container stopped (")
    assert reason in msg
    assert "invalid literal" not in msg


def test_stopped_container_pod_gone():
    msg = exec_with(ReasonKube(None, gone=True), STOPPED)
    assert "worker container stopped (" in msg
    assert "unknown" in msg


def test_other_exec_error_unchanged():
    msg = exec_with(ReasonKube("Error"), RuntimeError("boom"))
    assert msg.startswith("exec failed:")
