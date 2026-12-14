"""CI pods must stay off the shared node and carry memory limits (9 Nov OOM)."""

import textwrap
from pathlib import Path

import pytest
import yaml

CI_YML = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "ci.yml"
BUILD_YAML = Path(__file__).resolve().parents[2] / ".gitea" / "workflows" / "build.yaml"


def _pods(path: Path) -> list[dict]:
    workflow = yaml.safe_load(path.read_text())
    pods = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            lines = step.get("run", "").splitlines()
            block = None
            for line in lines:
                if block is None:
                    if line.rstrip().endswith("<<YAML"):
                        block = []
                elif line.strip() == "YAML":
                    doc = yaml.safe_load(textwrap.dedent("\n".join(block)))
                    if isinstance(doc, dict) and doc.get("kind") == "Pod":
                        pods.append(doc)
                    block = None
                else:
                    block.append(line)
    return pods


@pytest.mark.parametrize("path,minimum", [(CI_YML, 2), (BUILD_YAML, 1)])
def test_ci_pods_placement_and_memory_limits(path, minimum):
    pods = _pods(path)
    assert len(pods) >= minimum
    keys = set()
    for pod in pods:
        spec = pod["spec"]
        assert spec["nodeSelector"]["kubernetes.io/hostname"] == "worker01amd64"
        assert spec["nodeSelector"] == {"kubernetes.io/hostname": "worker01amd64"}
        assert "affinity" not in spec
        tol = spec["tolerations"][0]
        assert tol["key"].endswith("/dev")
        assert tol == {**tol, "operator": "Equal", "value": "true", "effect": "NoSchedule"}
        keys.add(tol["key"])
        for c in spec.get("initContainers", []) + spec["containers"]:
            res = c.get("resources", {})
            assert res.get("requests", {}).get("memory"), c["name"]
            assert res.get("limits", {}).get("memory"), c["name"]
    assert len(keys) == 1
