"""GET /api/v1/status/capacity and the get_capacity_status MCP tool."""

import pytest
from fastapi.testclient import TestClient
from test_mcp_http import call_raw
from test_stories import create_story

from app import pods
from app.main import create_app


class QuotaError(Exception):
    def __init__(self, status):
        super().__init__(f"({status})")
        self.status = status


class FakeKube:
    namespace = "fubala"

    def __init__(self, quota, listed):
        self.quota = quota
        self.listed = listed
        self.quota_names: list[str] = []

    def read_resource_quota(self, name):
        self.quota_names.append(name)
        if isinstance(self.quota, Exception):
            raise self.quota
        return self.quota

    def list_pods(self, label_selector):
        assert label_selector == pods.MANAGED_SELECTOR
        return self.listed


QUOTA = {
    "hard": {"limits.memory": "50Gi", "requests.memory": "20Gi", "pods": "8", "cpu": "9"},
    "used": {"limits.memory": "48Gi", "requests.memory": "12Gi", "pods": "7", "cpu": "1"},
}


@pytest.fixture
def client(tmp_path, monkeypatch, gateway):
    monkeypatch.setenv("FUBALA_DATABASE_PATH", str(tmp_path / "cap.db"))
    monkeypatch.setattr(pods, "in_cluster", lambda: True)
    with TestClient(create_app(gateway=gateway)) as c:
        yield c
    pods.set_kube_factory(None)


def fake_pods(client):
    a = create_story(client, title="a")["id"]
    b = create_story(client, title="b")["id"]
    client.post(f"/api/v1/stories/{b}/queue")
    client.portal.call(client.app.state.story_runner.stop)
    return [
        {"name": "p1", "story": a, "phase": "Running"},
        {"name": "p2", "story": a, "phase": "Pending"},
        {"name": "p3", "story": b, "phase": "Running"},
        {"name": "p4", "story": b, "phase": "Succeeded"},
        {"name": "p5", "story": None, "phase": "Running"},
        {"name": "p6", "story": "gone", "phase": "Running"},
    ], a, b


def test_capacity_reports_quota_and_pods_per_status(client):
    listed, a, b = fake_pods(client)
    kube = FakeKube(QUOTA, listed)
    pods.set_kube_factory(lambda: kube)
    status_a = client.get(f"/api/v1/stories/{a}").json()["status"]
    status_b = client.get(f"/api/v1/stories/{b}").json()["status"]

    res = client.get("/api/v1/status/capacity")

    assert res.status_code == 200
    body = res.json()
    assert body["quota"] == {
        "name": "fubala",
        "limits.memory": {"used": "48Gi", "hard": "50Gi"},
        "requests.memory": {"used": "12Gi", "hard": "20Gi"},
        "pods": {"used": "7", "hard": "8"},
    }
    expected = {status_a: 2, "unknown": 2}
    expected[status_b] = expected.get(status_b, 0) + 1
    assert body["pods_by_status"] == expected
    assert status_a != status_b
    assert kube.quota_names == ["fubala"]

    # the MCP tool returns the same numbers
    assert call_raw(client, "get_capacity_status", {}) == body


def test_capacity_quota_403_still_answers_200(client):
    listed, a, _ = fake_pods(client)
    pods.set_kube_factory(lambda: FakeKube(QuotaError(403), listed))

    res = client.get("/api/v1/status/capacity")

    assert res.status_code == 200
    body = res.json()
    assert body["quota"] == "unreadable: 403"
    assert sum(body["pods_by_status"].values()) == 5


def test_capacity_without_status_and_outside_cluster(client, monkeypatch):
    pods.set_kube_factory(lambda: FakeKube(None, []))
    body = client.get("/api/v1/status/capacity").json()
    assert body == {"quota": "unreadable: no status", "pods_by_status": {}}

    pods.set_kube_factory(None)
    monkeypatch.setattr(pods, "in_cluster", lambda: False)
    body = client.get("/api/v1/status/capacity").json()
    assert body == {"quota": "unreadable: not in cluster", "pods_by_status": {}}
