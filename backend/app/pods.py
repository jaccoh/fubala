"""Per-run worker pods: the PodExecutor (worker pods stories 1c and 3).

With ``run_executor`` = ``verify`` (or ``pod``), every trusted verify/test
command of a story run executes in ONE short-lived pod instead of the backend
process tree. The pod holds no credential at all (no ServiceAccount token, no
envFrom, no secret volume): the workspace goes in as a git bundle over exec
stdin (``workspaces.snapshot_bundle``), the verdict comes back as exit code
and output.

With ``run_executor`` = ``pod`` each headless CODE round also runs the
``claude`` CLI in that pod (`PodExecutor.run_headless`): the token and the
prompt travel only in an exec stdin frame, the stream feeds the board as
in-process, and the round's commits come back as a git bundle that
fast-forwards the local worktree.

In ``verify`` mode, ``PodUnavailable`` before a command starts sends it to the
in-process path for the rest of the run. There is no such fallback in ``pod``
mode, or in the cluster with ``worker_fallback_parallel`` 0
(``local_fallback_disabled``): the run waits. A full quota or node cap
(``QuotaFull``, ``FallbackCapFull``) makes the run wait in either mode. In the
cluster the code review never falls back to the server
(``StoryRunner._review_local_forbidden``). A headless run lost after its exec
started (``PodRunLost``) is an infrastructure failure instead: the round is
never rerun locally on top of half-known state.

The kubernetes client is imported lazily and only in `KubeApi`; tests inject a
fake with the same five methods.
"""

from __future__ import annotations

import base64
import dataclasses
import logging
import math
import os
import re
import secrets
import shlex
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from . import code_graph, headless, procs, refs, worker_tags, workspaces
from .settings_store import DEFAULTS

log = logging.getLogger(__name__)

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
MANAGED_LABEL = "app.kubernetes.io/managed-by"
MANAGED_VALUE = "fubala"
DEFAULT_STORY_LABEL = "fubala.dev/story"
MANAGED_SELECTOR = f"{MANAGED_LABEL}={MANAGED_VALUE}"

WORKER_UID = 10003
REPO_DIR = "/work/repo"
HEARTBEAT = "/work/.heartbeat"
HEARTBEAT_MAX_AGE = 900  # the pod's PID 1 exits once the heartbeat is older
HEARTBEAT_EVERY = 300.0  # the runner loop touches live pods this often
PENDING_LIMIT = 120.0  # a pod still Pending after this is deleted, run goes local
EXEC_MARGIN = 30.0  # backend outer bound on one exec: timeout + margin
MAX_OUTPUT = 400_000  # characters kept per exec (the tail; callers keep 4000)
MAX_PROCESSES = 4
CLAUDE_DIR = "/work/.claude"  # per-round CLAUDE_CONFIG_DIR: /work/.claude/<n>
TRANSCRIPT_CAP = 50_000_000  # bytes of the session JSONL copied back
CLOSE_TRANSCRIPT_TIMEOUT = 15.0  # transcript copy bound on cancel/kill
BUNDLE_END = "END-FUBALA-BUNDLE"
SPILL_BYTES = 64_000  # a CLI prompt over this goes through a file, not argv

POD_ENV = {
    "HOME": "/cache/home",
    "npm_config_cache": "/cache/npm",
    "UV_CACHE_DIR": "/cache/uv",
    "UV_PYTHON_PREFERENCE": "only-managed",
    "PYTEST_XDIST_AUTO_NUM_WORKERS": str(MAX_PROCESSES),
}

# PID 1: exit (pod -> Succeeded) once the heartbeat is stale. Parameterised so
# the test can run the very same script with a short interval.
WATCHDOG_TEMPLATE = (
    'hb="{hb}"; [ -e "$hb" ] || touch "$hb"; '
    "while :; do "
    'now=$(date +%s); last=$(date -r "$hb" +%s 2>/dev/null || echo 0); '
    "[ $((now - last)) -gt {limit} ] && exit 0; "
    "sleep {interval}; done"
)


def watchdog_script(
    heartbeat: str = HEARTBEAT, limit: int = HEARTBEAT_MAX_AGE, interval: int = 30
) -> str:
    return WATCHDOG_TEMPLATE.format(hb=heartbeat, limit=int(limit), interval=int(interval))


_REAP_TEMPLATE = r"""
tck=$(getconf CLK_TCK 2>/dev/null) || tck=100
[ "$tck" -gt 0 ] 2>/dev/null || tck=100
up=0; { read -r up _ < @PROC@/uptime; } 2>/dev/null; up=${up%%.*}; : "${up:=0}"
me=$$; starts=""
for d in @PROC@/[0-9]*; do
  p=${d##*/}
  case "$p" in 1|"$me") continue;; esac
  line=""; { read -r line < "$d/stat"; } 2>/dev/null || continue
  comm=${line#*(}; comm=${comm%)*}
  set -- ${line##*) }
  [ "$#" -ge 20 ] || continue
  case "$1" in Z|X) continue;; esac
  [ "$4" = 1 ] && continue
  ca=""; { IFS= read -r ca < "$d/cmdline"; } 2>/dev/null
  case "$ca" in "touch @HB@"|"touch@HB@") continue;; esac
  start=${20}
  age=$((up - start / tck)); [ "$age" -ge 0 ] || age=0
  printf '%s\t%s\t%s\t%.200s\n' "$p" "$age" "$comm" "$ca"
  starts="$starts $p:$start"
done
[ -n "$starts" ] || exit 0
pids=""; for e in $starts; do pids="$pids ${e%%:*}"; done
@KILL@ -TERM $pids 2>/dev/null
sleep @GRACE@
surv=""
for e in $starts; do
  p=${e%%:*}; line=""
  { read -r line < @PROC@/$p/stat; } 2>/dev/null || continue
  set -- ${line##*) }
  [ "$#" -ge 20 ] || continue
  case "$1" in Z|X) continue;; esac
  [ "${20}" = "${e#*:}" ] && surv="$surv $p"
done
[ -z "$surv" ] || @KILL@ -KILL $surv 2>/dev/null
exit 0
"""


def reap_script(
    proc: str = "/proc", kill: str = "kill", heartbeat: str = HEARTBEAT, grace: int = 2
) -> str:
    """POSIX sh that kills every process left in the pod, setsid escapees
    included, and prints one line per process: ``pid<TAB>age_s<TAB>comm<TAB>argv``.

    Spared: pid 1, session-1 processes (the watchdog and its `sleep`), the
    script itself, zombies, and the concurrent `touch <heartbeat>`. The scan
    uses builtins only (no forked helper, so nothing it spawns shows up in
    it); `stat` is parsed after the LAST `)`. SIGTERM, `grace` seconds, then
    SIGKILL for the pids still alive with the same starttime (pid reuse).
    The shell's `read` drops the NULs of /proc/<pid>/cmdline, so argv arrives
    with its arguments run together; the comm column keeps it readable."""
    return (
        _REAP_TEMPLATE.replace("@PROC@", proc)
        .replace("@KILL@", kill)
        .replace("@HB@", heartbeat)
        .replace("@GRACE@", str(int(grace)))
    )


_MEMCAP_TEMPLATE = r"""
pf=$1; cap=$2; out=$3
p=$$; ex=" 1 $$ "
while [ "$p" -gt 1 ]; do
  pp=""
  { while read -r k v _; do
      [ "$k" = PPid: ] && { pp=$v; break; }
    done < @PROC@/$p/status; } 2>/dev/null
  [ -n "$pp" ] || break
  ex="$ex$pp "; p=$pp
done
sp=""
trap 'kill $sp 2>/dev/null; exit 0' TERM
while [ ! -s "$pf" ]; do sleep 0.05; done
sid=""; read -r sid < "$pf"
while :; do
  sleep @INTERVAL@ & sp=$!; wait $sp
  for d in @PROC@/[0-9]*; do
    p=${d##*/}
    case "$ex" in *" $p "*) continue;; esac
    line=""; { read -r line < "$d/stat"; } 2>/dev/null || continue
    comm=${line#*(}; comm=${comm%)*}
    set -- ${line##*) }
    [ "$#" -ge 4 ] || continue
    case "$1" in Z|X) continue;; esac
    [ "$4" = "$sid" ] || continue
    kib=""
    { while read -r k v _; do
        [ "$k" = RssAnon: ] && { kib=$v; break; }
      done < "$d/status"; } 2>/dev/null
    [ -n "$kib" ] && [ "$kib" -gt "$cap" ] || continue
    kill -KILL "$p" 2>/dev/null
    echo "$p $comm $kib" >> "$out"
  done
done
"""


def memcap_script(proc: str = "/proc", interval: float = 0.25) -> str:
    """POSIX sh watcher for one exec. argv: $1 = the exec's pgid file (its
    content is the exec session id), $2 = cap in KiB, $3 = marker file.

    Every `interval` seconds it scans the processes of that session (builtins
    only; `stat` parsed after the LAST `)`, session = field 6) and runs
    `kill -KILL` on each whose `RssAnon` exceeds the cap, appending
    `pid comm kib` to the marker. RLIMIT_AS and a cgroup sub-limit are not an
    option here (virtual memory breaks node/V8; the pod user cannot write the
    cgroupfs). The watcher's own pid and every ancestor up to pid 1 (the
    wrapper shell included) are never killed, whatever their RSS."""
    return _MEMCAP_TEMPLATE.replace("@PROC@", proc).replace("@INTERVAL@", str(interval))


MEMCAP_SCRIPT = memcap_script()
MEMCAP_SENTINEL = "FUBALA-MEMCAP"
# started in the background (its pgid-file wait covers the not yet started
# command), stopped after the command; the marker lines go to stderr as
# sentinels. An empty $MEMCAP_SH starts no watcher.
_MEMCAP_START = (
    'mc=/work/.exec/{n}.memcap; rm -f "$mc"; wp=""; '
    'if [ -n "$MEMCAP_SH" ]; then sh -c "$MEMCAP_SH" _ /work/.exec/{n}.pgid "$MEMCAP_KIB" "$mc" & '
    "wp=$!; fi; "
)
_MEMCAP_STOP = (
    'rc=$?; if [ -n "$wp" ]; then kill $wp 2>/dev/null; wait $wp 2>/dev/null; fi; '
    'if [ -s "$mc" ]; then while read -r p c k; do '
    'echo "' + MEMCAP_SENTINEL + ' $p $c $k" >&2; done < "$mc"; fi; exit $rc'
)


class PodUnavailable(Exception):
    """The pod path cannot serve this call; the caller runs in-process."""


class ExecTimeout(Exception):
    """An exec outlived its outer bound (command timeout + margin)."""


class FallbackCapFull(Exception):
    """The worker pod landed on the backend node while worker_fallback_parallel
    runs already load it. The pod is deleted; the runner requeues the story,
    except a story with a test slot, which parks and keeps its place."""


class QuotaFull(FallbackCapFull):
    """The namespace ResourceQuota has no room for the worker pod; no pod was
    created. `.note` names the quota numbers."""

    def __init__(self, note: str) -> None:
        super().__init__(note)
        self.note = note


class PodRunLost(Exception):
    """A headless run was lost after its exec started (transport, commit or
    pull-back failure). The local worktree is untouched; the runner fails the
    story as infrastructure and never reruns the round locally."""


class PodCommitFailed(PodRunLost):
    """The pod is there, but the round's commit or pull-back failed."""


class PodWorkLost(Exception):
    """The pod's main tree did not reach the story branch, also after a second
    copy. Deliberately not a PodRunLost: that would requeue the story."""

    def __init__(self, paths: list[str], patch: str) -> None:
        super().__init__("coder work did not reach the story branch: " + ", ".join(paths))
        self.paths = paths
        self.patch = patch


@dataclasses.dataclass
class SideWork:
    """Changes in a stash entry or a second worktree of the pod."""

    source: str
    paths: list[str]
    patch: str


class KubeApi(Protocol):
    namespace: str

    def create_pod(self, body: dict[str, Any]) -> None: ...

    def read_resource_quota(self, name: str) -> dict[str, Any] | None:
        """{"hard": {k: str}, "used": {k: str}}, or None when unreadable."""
        ...

    def read_pod(self, name: str) -> dict[str, Any] | None:
        """{"phase": str, "node": str | None, "terminated_reason": str | None},
        or None when the pod is gone."""
        ...

    def delete_pod(self, name: str) -> None: ...

    def list_pods(self, label_selector: str) -> list[dict[str, Any]]:
        """[{"name", "story": str | None, "node": str | None, "phase": str | None}]"""
        ...

    def exec(
        self,
        name: str,
        argv: list[str],
        stdin_bytes: bytes | None,
        on_output: Callable[[str], None] | None,
        timeout: float,
    ) -> tuple[int, str, str]:
        """Run argv in the pod; (returncode, stdout, stderr)."""
        ...


def is_stopped_container_error(exc: Exception) -> bool:
    """A failed exec on a stopped container: the kubernetes client parses the
    error message as an exit code and raises a ValueError."""
    text = str(exc)
    return "cannot exec in a stopped container" in text or (
        isinstance(exc, ValueError) and "invalid literal for int()" in text
    )


def stopped_container_message(kube: KubeApi, name: str) -> str:
    try:
        pod = kube.read_pod(name)
        reason = "unknown (pod gone)" if pod is None else pod.get("terminated_reason") or "unknown"
    except Exception:  # noqa: BLE001 - never masks the original failure
        reason = "unknown"
    return f"worker container stopped ({name}, last state: {reason})"


# ---- environment / preflight ----------------------------------------------------


def in_cluster() -> bool:
    return (SA_DIR / "token").is_file() and (SA_DIR / "namespace").is_file()


def worker_image_repo() -> str:
    """Registry path of the worker image, without tag (env, read per call)."""
    return os.environ.get("FUBALA_WORKER_IMAGE_REPO", "").strip()


def story_label() -> str:
    """Pod label key that maps a worker pod to its story id."""
    return os.environ.get("FUBALA_STORY_LABEL", "").strip() or DEFAULT_STORY_LABEL


def dev_node_label() -> str:
    """Node label key of the dev node (empty = no toleration or affinity)."""
    return os.environ.get("FUBALA_DEV_NODE_LABEL", "").strip()


def backend_node() -> str:
    return os.environ.get("NODE_NAME", "")


def preflight(worker_image: str) -> str | None:
    """Why the pod path cannot work here (None = it can)."""
    if not in_cluster():
        return "no in-cluster ServiceAccount token or namespace file"
    missing = [v for v in ("POD_NAME", "POD_UID", "NODE_NAME") if not os.environ.get(v)]
    if missing:
        return f"{', '.join(missing)} not set in the backend environment"
    if not (worker_image or "").strip():
        return "worker_image is empty"
    if not worker_image_repo():
        return "FUBALA_WORKER_IMAGE_REPO is not set"
    try:
        import kubernetes  # noqa: F401
    except Exception as e:  # noqa: BLE001 - any import failure means "no pods"
        return f"kubernetes client import failed: {e}"
    return None


class RealKubeApi:
    """The kubernetes-client backed KubeApi (lazy import, in-cluster config)."""

    def __init__(self) -> None:
        from kubernetes import client, config

        config.load_incluster_config()
        self._client = client
        self._core = client.CoreV1Api()
        self.namespace = (SA_DIR / "namespace").read_text().strip()

    def create_pod(self, body: dict[str, Any]) -> None:
        self._core.create_namespaced_pod(self.namespace, body)

    def read_resource_quota(self, name: str) -> dict[str, Any] | None:
        quota = self._core.read_namespaced_resource_quota(name, self.namespace)
        status = quota.status
        if status is None:
            return None
        return {"hard": dict(status.hard or {}), "used": dict(status.used or {})}

    def read_pod(self, name: str) -> dict[str, Any] | None:
        from kubernetes.client.exceptions import ApiException

        try:
            pod = self._core.read_namespaced_pod(name, self.namespace)
        except ApiException as e:
            if e.status == 404:
                return None
            raise
        reason = None
        statuses = pod.status.container_statuses
        if statuses:
            for state in (statuses[0].state, statuses[0].last_state):
                terminated = state.terminated if state else None
                if terminated and terminated.reason:
                    reason = terminated.reason
                    break
        return {"phase": pod.status.phase, "node": pod.spec.node_name, "terminated_reason": reason}

    def delete_pod(self, name: str) -> None:
        from kubernetes.client.exceptions import ApiException

        try:
            self._core.delete_namespaced_pod(name, self.namespace, grace_period_seconds=0)
        except ApiException as e:
            if e.status != 404:
                raise

    def list_pods(self, label_selector: str) -> list[dict[str, Any]]:
        res = self._core.list_namespaced_pod(self.namespace, label_selector=label_selector)
        return [
            {
                "name": p.metadata.name,
                "story": (p.metadata.labels or {}).get(story_label()),
                "node": p.spec.node_name,
                "phase": p.status.phase,
            }
            for p in res.items
        ]

    def exec(
        self,
        name: str,
        argv: list[str],
        stdin_bytes: bytes | None,
        on_output: Callable[[str], None] | None,
        timeout: float,
    ) -> tuple[int, str, str]:
        from kubernetes.stream import stream

        deadline = time.monotonic() + timeout
        ws = stream(
            self._core.connect_get_namespaced_pod_exec,
            name,
            self.namespace,
            command=argv,
            stderr=True,
            stdin=stdin_bytes is not None,
            stdout=True,
            tty=False,
            _preload_content=False,
        )
        out: list[str] = []
        err: list[str] = []
        try:
            if stdin_bytes is not None:
                # the exec stdin has no reliable EOF: the payload is
                # length-prefixed and the remote side reads exactly that much
                for i in range(0, len(stdin_bytes), 1 << 16):
                    ws.write_stdin(stdin_bytes[i : i + (1 << 16)])
            while ws.is_open():
                if time.monotonic() > deadline:
                    raise TimeoutError(f"exec in {name} exceeded {timeout:.0f}s")
                ws.update(timeout=1)
                while ws.peek_stdout():
                    chunk = ws.read_stdout()
                    out.append(chunk)
                    if on_output is not None:
                        on_output(chunk)
                while ws.peek_stderr():
                    err.append(ws.read_stderr())
            rc = ws.returncode
        finally:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - closing is best effort
                log.debug("closing exec stream failed", exc_info=True)
        return (rc if isinstance(rc, int) else 1), "".join(out), "".join(err)


_kube_factory: Callable[[], KubeApi] = RealKubeApi


def set_kube_factory(factory: Callable[[], KubeApi] | None) -> None:
    """Tests inject a fake client here (None restores the real one)."""
    global _kube_factory
    _kube_factory = factory or RealKubeApi


# ---- pod spec -------------------------------------------------------------------


def pod_deadline(settings: dict[str, Any], mode: str = "verify") -> int:
    """activeDeadlineSeconds: the coder headroom plus EVERY verify round. In
    pod mode every round's coder also runs in the pod, so the headless
    timeout counts once per round."""
    headless_s = float(settings.get("headless_timeout_seconds", 2400))
    verify = float(settings.get("verify_timeout", 600))
    rounds = 1 + int(settings.get("verify_fix_rounds", 2))
    coder_rounds = rounds if mode == "pod" else 1
    return int(math.ceil(headless_s * coder_rounds + verify * rounds))


_CPU_RE = re.compile(r"^(?:(\d+)m|(\d+(?:\.\d+)?))$")
_MEM_RE = re.compile(r"^(\d+)(Mi|Gi)$")


def parse_cpu_millicores(value: str) -> int:
    """A Kubernetes CPU quantity ("1500m", "4", "1.5") in millicores."""
    m = _CPU_RE.match(value or "")
    if not m:
        raise ValueError(f"bad CPU quantity: {value!r} (use e.g. 1500m or 4)")
    return int(m.group(1)) if m.group(1) is not None else round(float(m.group(2)) * 1000)


def parse_memory_bytes(value: str) -> int:
    """A Kubernetes memory quantity ("2Gi", "512Mi") in bytes."""
    m = _MEM_RE.match(value or "")
    if not m:
        raise ValueError(f"bad memory quantity: {value!r} (use e.g. 512Mi or 2Gi)")
    return int(m.group(1)) * (1 << 20 if m.group(2) == "Mi" else 1 << 30)


def quota_name(namespace: str) -> str:
    """Name of the namespace ResourceQuota (env FUBALA_QUOTA_NAME, else the namespace)."""
    return os.environ.get("FUBALA_QUOTA_NAME", "").strip() or namespace


def _quantity_bytes(value: str) -> int:
    """A quota quantity ("48Gi", "512Mi", plain bytes) in bytes."""
    m = re.match(r"^(\d+)(Ki|Mi|Gi|Ti)?$", str(value))
    if not m:
        raise ValueError(f"bad quantity: {value!r}")
    return int(m.group(1)) << {None: 0, "Ki": 10, "Mi": 20, "Gi": 30, "Ti": 40}[m.group(2)]


def quota_preflight(kube: KubeApi, memory_limit: str, memory_request: str) -> str | None:
    """A wait note when the namespace quota would refuse the worker pod, else None.
    Unreadable quota (any error) counts as room: the Pending wait handles it."""
    try:
        quota = kube.read_resource_quota(quota_name(kube.namespace))
        if quota is None:
            warn_once(
                "quota-unreadable",
                "quota unreadable (no quota): falling back to the pending wait",
            )
            return None
        hard, used = quota["hard"], quota["used"]
        new = {
            "limits.memory": parse_memory_bytes(memory_limit),
            "requests.memory": parse_memory_bytes(memory_request),
            "pods": 1,
        }
        shown: dict[str, str] = {}
        refused: set[str] = set()
        for key, add in new.items():
            if key not in hard:
                continue
            h, u = str(hard[key]), str(used.get(key, "0"))
            if key == "pods":
                over = int(u) + add > int(h)
            else:
                over = _quantity_bytes(u) + add > _quantity_bytes(h)
            shown[key] = f"{key} {u}/{h}"
            if over:
                refused.add(key)
    except Exception as e:  # noqa: BLE001 - 403, 404, parse errors: all degrade
        why = str(getattr(e, "status", None) or type(e).__name__)
        warn_once(
            "quota-unreadable",
            f"quota unreadable ({why}): falling back to the pending wait",
        )
        return None
    if not refused:
        return None
    # limits.memory and pods always show when present; requests.memory only when it refuses
    parts = [v for k, v in shown.items() if k != "requests.memory" or k in refused]
    return f"waiting: namespace quota full ({', '.join(parts)})"


def build_pod_spec(
    *,
    name: str,
    story_id: str,
    image: str,
    owner_name: str,
    owner_uid: str,
    node_name: str,
    deadline_seconds: int,
    cpu_request: str = DEFAULTS["worker_cpu_request"],
    cpu_limit: str = DEFAULTS["worker_cpu_limit"],
    memory_request: str = DEFAULTS["worker_memory_request"],
    memory_limit: str = DEFAULTS["worker_memory_limit"],
    story_label: str = DEFAULT_STORY_LABEL,
    dev_node_label: str = "",
    require_dev_node: bool = False,
) -> dict[str, Any]:
    """The worker pod manifest. Pure: no client, no os.environ.

    With a dev_node_label the pod tolerates that node's taint and prefers it
    (the backend node stays allowed); without one there is no scheduling hint.
    With require_dev_node as well, only the dev node is allowed (no hostname term).
    """
    scheduling: dict[str, Any] = {}
    if dev_node_label:
        dev = {"key": dev_node_label, "operator": "In", "values": ["true"]}
        terms: list[dict[str, Any]] = [{"matchExpressions": [dev]}]
        if not require_dev_node:
            terms.append(
                {
                    "matchExpressions": [
                        {
                            "key": "kubernetes.io/hostname",
                            "operator": "In",
                            "values": [node_name],
                        }
                    ]
                }
            )
        scheduling = {
            "tolerations": [
                {
                    "key": dev_node_label,
                    "operator": "Equal",
                    "value": "true",
                    "effect": "NoSchedule",
                }
            ],
            "affinity": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": terms},
                    "preferredDuringSchedulingIgnoredDuringExecution": [
                        {"weight": 100, "preference": {"matchExpressions": [dev]}}
                    ],
                }
            },
        }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "labels": {MANAGED_LABEL: MANAGED_VALUE, story_label: story_id},
            "ownerReferences": [
                {
                    "apiVersion": "v1",
                    "kind": "Pod",
                    "name": owner_name,
                    "uid": owner_uid,
                    "blockOwnerDeletion": False,
                    "controller": False,
                }
            ],
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "activeDeadlineSeconds": deadline_seconds,
            **scheduling,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": WORKER_UID,
                "runAsGroup": WORKER_UID,
                "fsGroup": WORKER_UID,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "worker",
                    "image": image,
                    "command": ["sh", "-c", watchdog_script()],
                    "env": [{"name": k, "value": v} for k, v in POD_ENV.items()],
                    "resources": {
                        "requests": {"cpu": cpu_request, "memory": memory_request},
                        "limits": {"cpu": cpu_limit, "memory": memory_limit},
                    },
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                        "runAsNonRoot": True,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "volumeMounts": [
                        {"name": "work", "mountPath": "/work"},
                        {"name": "cache", "mountPath": "/cache"},
                    ],
                }
            ],
            "volumes": [
                {"name": "work", "emptyDir": {}},
                {"name": "cache", "emptyDir": {}},
            ],
        },
    }


# ---- exec wrappers --------------------------------------------------------------

_EXEC_OUTER = (
    'cd "$1" || exit 125; cmd=$2; '
    'mkdir -p "$HOME" /work/.exec; touch ' + HEARTBEAT + "; "
    "MEMCAP_SH=@MEMCAP_SH@; MEMCAP_KIB=@MEMCAP_KIB@; "
    + _MEMCAP_START
    + "setsid --wait sh -c "
    '\'echo $$ > "$0"; exec timeout --kill-after=10 {t} sh -c "$1" </dev/null\' '
    '/work/.exec/{n}.pgid "$cmd"; '
    + _MEMCAP_STOP
)

# One mutation run. argv: $1 = cwd, $2 = repo-relative file, $3 = command,
# $4 = timeout seconds, $5 = exec number, $6/$7 (optional) = the memcap watcher
# script and its cap in KiB (see memcap_script); stdin = "<N>\n" then the N bytes of
# the mutated file. The exec stdin never gets EOF (see RealKubeApi.exec), so
# the file is read with `head -c` (never `cat`, which would block until the
# backend's bound closes the stream) and a short write exits 125. Nothing else
# reads stdin: the command runs under `timeout` like _EXEC_OUTER with
# </dev/null, and the trap restores the file from the snapshot checkout
# whatever happens.
_MUTATE_SCRIPT = (
    'cd "$1" || exit 125; f=$2; cmd=$3; t=$4; n=$5; '
    'mkdir -p "$HOME" /work/.exec; touch ' + HEARTBEAT + "; "
    "wp=\"\"; trap 'git checkout -q -- \"$f\" 2>/dev/null; "
    "[ -z \"$wp\" ] || kill $wp 2>/dev/null' EXIT; trap 'exit 143' INT TERM HUP; "
    'read -r len || exit 125; head -c "$len" > "$f" || exit 125; '
    's=$(wc -c < "$f") || exit 125; [ "$s" -eq "$len" ] || exit 125; '
    "MEMCAP_SH=$6; MEMCAP_KIB=$7; "
    + _MEMCAP_START.replace("{n}", "$n")
    + "setsid --wait sh -c "
    '\'echo $$ > "$0"; exec timeout --kill-after=10 "$1" sh -c "$2" </dev/null\' '
    '"/work/.exec/$n.pgid" "$t" "$cmd"; '
    + _MEMCAP_STOP
)

# One prompt spill. argv: $1 = target path; stdin = "<N>\n" then the N bytes.
# `head -c` and not `cat`: the exec stdin never gets EOF (see RealKubeApi.exec),
# so `cat` would block until the backend's bound. A short write exits 125, so
# the CLI never runs on a truncated file.
# story refs (app/refs.py): a length-prefixed tar on stdin, unpacked into
# /work/refs (outside REPO_DIR, so never in a diff or commit)
REFS_DIR = "/work/refs"
_REFS_SCRIPT = (
    "rm -rf " + REFS_DIR + " && mkdir -p " + REFS_DIR + " || exit 125; "
    "read -r len || exit 125; "
    'head -c "$len" | tar -x -C ' + REFS_DIR + " || exit 125"
)

_SPILL_SCRIPT = (
    "mkdir -p /work/.exec || exit 125; "
    "read -r len || exit 125; "
    'head -c "$len" > "$1" || exit 125; '
    's=$(wc -c < "$1") || exit 125; [ "$s" -eq "$len" ] || exit 125'
)

# stdin: "<N>\n" then N bytes of git bundle; $1 = snapshot ref, $2 = sha,
# $3 (optional, headless) = the snapshot's parent: `reset -q` to it so the
# pod's HEAD equals the local HEAD and uncommitted work stays uncommitted;
# $4 (optional) = the target ref (refs/remotes/origin/<t>) a full bundle carries,
# $5 (optional) = the default branch's ref, when the target is another branch
SYNC_SCRIPT = (
    "set -e; mkdir -p /work/.exec; touch " + HEARTBEAT + "; "
    'read -r n; head -c "$n" > /work/.bundle; '
    "[ -d " + REPO_DIR + "/.git ] || git init -q " + REPO_DIR + "; "
    "cd " + REPO_DIR + "; "
    'if [ "$n" -gt 0 ]; then '
    'git fetch -q --no-tags /work/.bundle "+$1:refs/fubala/snap"; '
    'if [ -n "${4:-}" ]; then git fetch -q --no-tags /work/.bundle "+$4:$4" || true; fi; '
    'if [ -n "${5:-}" ]; then git fetch -q --no-tags /work/.bundle "+$5:$5" || true; fi; fi; '
    'git checkout -q --force --detach "$2"; git clean -fdq; rm -f /work/.bundle; '
    'if [ -n "${3:-}" ]; then git reset -q "$3"; fi'
)

# Recreate a take-in conflict. $1 = the round's start sha, $2 = MERGE_HEAD.
# stdout: the unmerged paths. A merge conflict (git exit 1) is expected.
MERGE_SCRIPT = (
    "cd " + REPO_DIR + " || exit 125; "
    'git reset -q --hard "$1" && git clean -fdq || exit 125; '
    'git -c user.name=fubala -c user.email=fubala@local merge --no-ff --no-commit "$2" >&2; '
    'r=$?; [ "$r" -le 1 ] || exit 125; '
    "git diff --name-only --diff-filter=U"
)

# The headless CLI run. argv: $1 = cwd, $2 = exec number; NEITHER the token
# nor the prompt (exec argv ends up in API-server URLs and audit logs). stdin
# is a length-prefixed frame (`headless_frame`):
#   "<timeout> <n_env> <n_args>\n"
#   n_env x "<NAME> <len>\n" + <len> bytes
#   n_args x "<len>\n" + <len> bytes          (the CLI argv; a code round's prompt
#   is a file in the pod, a spec session's up to SPILL_BYTES is in the argv)
# parsed with shell builtins and `head -c` (which never reads past <len>);
# the values are exported into the CLI's environment only: never written to
# a file, never echoed. The trailing `x` keeps trailing newlines intact.
HEADLESS_SCRIPT = (
    'cd "$1" || exit 125; n=$2; mkdir -p /work/.exec; touch ' + HEARTBEAT + "; "
    "read -r t ne na || exit 125; "
    'i=0; while [ "$i" -lt "$ne" ]; do '
    'read -r k len || exit 125; v=$(head -c "$len"; printf x); '
    'case "$k" in [A-Za-z_]*) export "$k=${v%x}" ;; *) exit 125 ;; esac; '
    "i=$((i + 1)); done; "
    'set --; i=0; while [ "$i" -lt "$na" ]; do '
    'read -r len || exit 125; v=$(head -c "$len"; printf x); '
    'set -- "$@" "${v%x}"; i=$((i + 1)); done; unset v; '
    'mkdir -p "$HOME" "$CLAUDE_CONFIG_DIR"; '
    "exec setsid --wait sh -c "
    '\'echo $$ > "$0"; t=$1; shift; exec timeout --kill-after=10 "$t" "$@" </dev/null\' '
    '"/work/.exec/$n.pgid" "$t" "$@"'
)

# $1 = the round's start sha. stdout: "head <sha>\n", and when HEAD moved
# "len <N>\n" + N chars of base64 bundle (start..HEAD) + BUNDLE_END line:
# exec stdout is text, so the binary bundle travels base64-encoded.
PULL_SCRIPT = (
    "cd " + REPO_DIR + " || exit 125; touch " + HEARTBEAT + "; "
    'h=$(git rev-parse HEAD) || exit 125; echo "head $h"; '
    '[ "$h" = "$1" ] && exit 0; '
    'git bundle create /work/.pull.bundle "$1..HEAD" >&2 || exit 125; '
    "base64 /work/.pull.bundle > /work/.pull.b64 && "
    'echo "len $(wc -c < /work/.pull.b64)" && cat /work/.pull.b64 && '
    "echo " + BUNDLE_END + "; rc=$?; rm -f /work/.pull.bundle /work/.pull.b64; exit $rc"
)

# $1 = the round's start sha. stdout: "len <N>\n" + N chars of base64 (the
# `diff-index --raw -z` of the main tree's files against start) + BUNDLE_END.
# A scratch index, so neither `git status` nor the real index is trusted.
MANIFEST_SCRIPT = (
    "cd " + REPO_DIR + " || exit 125; touch " + HEARTBEAT + "; "
    "mkdir -p /work/.exec || exit 125; x=/work/.exec/manifest.index; "
    "o=/work/.exec/manifest.out; rm -f $x; export GIT_INDEX_FILE=$x; "
    "git read-tree HEAD && git add -A >&2 && "
    'git diff-index --cached --raw --no-abbrev --no-renames -z "$1" > $o && '
    "base64 $o > $o.b64 && "
    'echo "len $(wc -c < $o.b64)" && cat $o.b64 && echo ' + BUNDLE_END + "; "
    "rc=$?; rm -f $x $o $o.b64; exit $rc"
)

# $1 = a worktree. stdout: the tree id of its files as they are now
# (untracked, non-ignored ones included), through a scratch index.
TREE_SCRIPT = (
    'cd "$1" || exit 125; touch ' + HEARTBEAT + "; "
    "mkdir -p /work/.exec || exit 125; x=/work/.exec/scan.index; rm -f $x; "
    "export GIT_INDEX_FILE=$x; "
    "git read-tree HEAD && git add -A >&2 && git write-tree; "
    "rc=$?; rm -f $x; exit $rc"
)

# $1 = a round's CLAUDE_CONFIG_DIR, $2 = byte cap: the newest session JSONL
# (exit 3 when the CLI wrote none)
TRANSCRIPT_SCRIPT = (
    'fs=$(find "$1/projects" -type f -name "*.jsonl" 2>/dev/null); '
    '[ -n "$fs" ] || exit 3; f=$(ls -t $fs | head -n 1); head -c "$2" "$f"'
)

KILL_SCRIPT = (
    'for f in /work/.exec/*.pgid; do [ -f "$f" ] && kill -TERM -- "-$(cat "$f")" '
    "2>/dev/null; done; sleep 10; "
    'for f in /work/.exec/*.pgid; do [ -f "$f" ] && kill -KILL -- "-$(cat "$f")" '
    "2>/dev/null; done; true"
)


REAP_SCRIPT = reap_script()
REAP_TIMEOUT = 20.0  # bound on the reap exec after a run
CLOSE_REAP_TIMEOUT = 15.0  # ... and on cancel/kill


def parse_reap_output(out: str, literals: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """REAP_SCRIPT stdout -> ``{command, pid, age_s}`` entries (command
    redacted of `literals`). Malformed lines are skipped."""
    entries: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        try:
            pid, age = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        comm, argv = parts[2], parts[3].strip()
        command = f"{comm} ({argv})" if argv else f"[{comm}]"
        entries.append({"command": headless._redact(command, literals), "pid": pid, "age_s": age})
    return entries


def exec_argv(
    command: str, cwd: str, timeout: float, n: int, cap_kib: int | None = None
) -> list[str]:
    script = _EXEC_OUTER.format(t=max(1, int(math.ceil(timeout))), n=n)
    # the watcher text travels inside the script, so the argv shape stays put
    script = script.replace(
        "@MEMCAP_SH@", shlex.quote(MEMCAP_SCRIPT) if cap_kib else "''"
    ).replace("@MEMCAP_KIB@", str(cap_kib or 0))
    return ["sh", "-c", script, "_", cwd, command]


def split_memcap(err: str, cap_kib: int) -> tuple[str, list[str]]:
    """Strip the FUBALA-MEMCAP sentinel lines from `err`; return the rest and
    one `memory cap exceeded: ...` line per killed process."""
    kept, notes = [], []
    for line in err.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0] == MEMCAP_SENTINEL and parts[-1].isdigit():
            comm = " ".join(parts[2:-1])
            notes.append(
                f"memory cap exceeded: {comm} (pid {parts[1]}) reached "
                f"{int(parts[-1]) // 1024} MiB, cap {cap_kib // 1024} MiB"
            )
        else:
            kept.append(line)
    return "\n".join(kept), notes


def headless_frame(timeout: float, env: dict[str, str], argv: list[str]) -> bytes:
    """The HEADLESS_SCRIPT stdin frame (see there); lengths are in bytes."""
    out = [f"{max(1, int(math.ceil(timeout)))} {len(env)} {len(argv)}\n".encode()]
    for key, value in env.items():
        raw = value.encode()
        out += [f"{key} {len(raw)}\n".encode(), raw]
    for arg in argv:
        raw = arg.encode()
        out += [f"{len(raw)}\n".encode(), raw]
    return b"".join(out)


def _stdin_file_argv(path: str, argv: list[str]) -> list[str]:
    """`argv` with the pod file `path` on stdin: opened, then unlinked, then
    the command runs; a failed open ends the shell."""
    script = 'f=$1; shift; exec <"$f" || exit 125; rm -f "$f"; exec "$@"'
    return ["sh", "-c", script, "_", path, *argv]


def parse_pull_output(out: str) -> tuple[str, str | None]:
    """PULL_SCRIPT stdout -> (pod head, base64 bundle text or None when HEAD
    did not move). Raises ValueError on a malformed frame."""
    head_line, _, rest = out.partition("\n")
    if not head_line.startswith("head "):
        raise ValueError("no head line")
    pod_head = head_line[5:].strip()
    if not rest.strip():
        return pod_head, None
    len_line, _, rest = rest.partition("\n")
    if not len_line.startswith("len "):
        raise ValueError("no length line")
    n = int(len_line[4:].strip())
    data, tail = rest[:n], rest[n:]
    if len(data) != n or tail.strip() != BUNDLE_END:
        raise ValueError("truncated bundle frame")
    return pod_head, data


def parse_manifest_output(out: str) -> str:
    """MANIFEST_SCRIPT stdout -> the raw diff text. Raises ValueError on a
    missing or cut frame."""
    len_line, _, rest = out.partition("\n")
    if not len_line.startswith("len "):
        raise ValueError("no length line")
    n = int(len_line[4:].strip())
    data, tail = rest[:n], rest[n:]
    if len(data) != n or tail.strip() != BUNDLE_END:
        raise ValueError("truncated manifest frame")
    return base64.b64decode(data).decode("utf-8", "surrogateescape")


Version = tuple[str, str] | None  # (mode, blob id); None = deleted


def parse_raw_diff(text: str) -> list[tuple[str, Version]]:
    """`--raw -z --no-renames` output -> (path, new version) entries."""
    entries: list[tuple[str, Version]] = []
    tokens = iter(text.split("\0"))
    for token in tokens:
        meta = token.lstrip("\n")
        if not meta.startswith(":"):
            continue
        _old_mode, mode, _old_sha, sha, status = meta[1:].split()
        entries.append((next(tokens), None if status == "D" else (mode, sha)))
    return entries


def parse_ls_tree(text: str) -> dict[str, Version]:
    """`ls-tree -r -z` output -> path -> version."""
    out: dict[str, Version] = {}
    for token in text.split("\0"):
        meta, tab, path = token.partition("\t")
        if tab:
            mode, _type, sha = meta.split()
            out[path] = (mode, sha)
    return out


def _ignored_artefacts(paths: list[str], protected: set[str]) -> set[str]:
    return set(workspaces.artefact_matches(paths)) - protected


class _LineBuffer:
    """Re-split exec stdout chunks into whole lines for the stream reader."""

    def __init__(self, sink: Callable[[str], None]) -> None:
        self._sink = sink
        self._buf = ""

    def feed(self, chunk: str) -> None:
        self._buf += chunk
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            self._sink(line + "\n")

    def flush(self) -> None:
        if self._buf:
            rest, self._buf = self._buf, ""
            self._sink(rest)


_XDIST_FLAG_RE = re.compile(r"(?<!\S)(-n|--numprocesses)(=|\s+)?([^\s;&|]+)")
_SEGMENT_SPLIT_RE = re.compile(r"(&&|\|\||;|\|)")


def add_maxprocesses(command: str) -> str:
    """Cap xdist in pod commands: pytest segments with -n/--numprocesses get
    --maxprocesses=4 appended (so `-n auto` cannot read the node's core count)."""
    parts = _SEGMENT_SPLIT_RE.split(command)
    for i in range(0, len(parts), 2):
        seg = parts[i]
        if "--maxprocesses" in seg:
            continue
        if not any(t.rsplit("/", 1)[-1] == "pytest" for t in seg.split()):
            continue
        if not _XDIST_FLAG_RE.search(seg):
            continue
        stripped = seg.rstrip()
        parts[i] = f"{stripped} --maxprocesses={MAX_PROCESSES}{seg[len(stripped) :]}"
    return "".join(parts)


_MAXPROCESSES_RE = re.compile(r"(?<!\S)--maxprocesses(?:=|\s+)(\d+)")


def match_xdist(test_command: str, verify_command: str) -> str:
    """The test command with the verify command's -n and --maxprocesses on its
    pytest segments. Unchanged when the verify pytest has no -n: the project
    may lack xdist."""

    def is_pytest(seg: str) -> bool:
        return any(t.rsplit("/", 1)[-1] == "pytest" for t in seg.split())

    for seg in _SEGMENT_SPLIT_RE.split(verify_command)[::2]:
        flag = _XDIST_FLAG_RE.search(seg)
        if flag and is_pytest(seg):
            break
    else:
        return test_command
    cap = _MAXPROCESSES_RE.search(seg)
    add = f" -n {flag[3]} --maxprocesses={cap[1] if cap else MAX_PROCESSES}"
    parts = _SEGMENT_SPLIT_RE.split(test_command)
    for i in range(0, len(parts), 2):
        seg = parts[i]
        if is_pytest(seg) and not _XDIST_FLAG_RE.search(seg):
            stripped = seg.rstrip()
            parts[i] = f"{stripped}{add}{seg[len(stripped) :]}"
    return "".join(parts)


# ---- the executor ---------------------------------------------------------------

_WARNED: set[str] = set()
_WARN_LOCK = threading.Lock()


def warn_once(cause: str, message: str) -> None:
    """One log.warning per process per cause."""
    with _WARN_LOCK:
        if cause in _WARNED:
            return
        _WARNED.add(cause)
    log.warning("worker pod fallback (%s): %s", cause, message)


_FALLBACK_LOCK = threading.Lock()
_FALLBACK_HELD: set[str] = set()


def fallback_cap(settings: dict) -> int:
    """worker_fallback_parallel; missing or None gives the default, 0 stays 0."""
    value = settings.get("worker_fallback_parallel")
    if value is None:
        return int(DEFAULTS["worker_fallback_parallel"])
    return int(value)


def pending_limit(settings: dict) -> int:
    """worker_pending_limit_s; missing or None gives the default, 0 stays 0."""
    value = settings.get("worker_pending_limit_s")
    if value is None:
        return int(DEFAULTS["worker_pending_limit_s"])
    return int(value)


def local_fallback_disabled(settings: dict) -> bool:
    """run_executor pod, or in-cluster with a fallback cap of 0: no run may fall
    back to the server process."""
    if settings.get("run_executor") == "pod":
        return True
    return bool(backend_node()) and fallback_cap(settings) == 0


def try_claim_fallback(story_id: str, cap: int, kube: KubeApi | None) -> bool:
    """Claim one of `cap` slots on the backend node for this story. The count
    is the union by story id of live managed pods placed on the backend node
    and the held claims, minus the caller. A failing pod listing counts the
    held claims only: a broken API must not stall the board."""
    with _FALLBACK_LOCK:
        counted = set(_FALLBACK_HELD)
        if kube is not None:
            try:
                for pod in kube.list_pods(MANAGED_SELECTOR):
                    if pod.get("node") == backend_node() and pod.get("phase") not in (
                        "Succeeded",
                        "Failed",
                    ):
                        counted.add(pod.get("story") or pod["name"])
            except Exception as e:  # noqa: BLE001
                warn_once("fallback-list", f"listing pods for the fallback cap failed: {e}")
        counted.discard(story_id)
        if len(counted) >= cap:
            return False
        _FALLBACK_HELD.add(story_id)
        return True


def release_fallback(story_id: str) -> None:
    with _FALLBACK_LOCK:
        _FALLBACK_HELD.discard(story_id)


_LIVE: dict[str, PodExecutor] = {}
_LIVE_LOCK = threading.Lock()


# a non-blocking return_in_wait that looked at no work
RETURN_BUSY = "busy"
RETURN_NOT_RUNNING = "the pod is not running"


class PodExecutor:
    """One pod per story run, created lazily by `prepare()`, deleted by
    `close()` (and by kill_story / the sweeps)."""

    is_pod = True

    def __init__(
        self,
        story_id: str,
        settings: dict[str, Any],
        *,
        story_log: Callable[[str], None] | None = None,
        on_output: Callable[[str], None] | None = None,
        on_output_start: Callable[[], None] | None = None,
        on_devnode_wait: Callable[[bool], None] | None = None,
        on_pod_event: Callable[[str, dict[str, Any]], None] | None = None,
        kube_factory: Callable[[], KubeApi] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        mode: str = "verify",
    ) -> None:
        self.story_id = story_id
        self.mode = mode
        self.settings = settings
        self.node_name: str | None = None
        self.pod_name: str | None = None
        self.disabled = False
        self.unavailable_reason: str | None = None  # why the pod path is disabled
        self._story_log = story_log
        self._on_output = on_output
        self._on_output_start = on_output_start
        self._on_devnode_wait = on_devnode_wait
        self._on_pod_event = on_pod_event
        self._kube_factory = kube_factory
        self._kube: KubeApi | None = None
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.RLock()  # serializes prepare/sync/run
        self._state = threading.Lock()  # guards the pod identity; never held across IO
        self._synced_sha: str | None = None
        self._created_at: float | None = None  # clock() at create_pod, per pod
        self._running_at: float | None = None  # clock() at Running, per pod
        self._pending_wait: tuple[str, float] | None = None  # (pod, start) of the W1 wait
        self._exec_n = 0
        # staged story refs to ship to the pod before a CLI session (set by
        # the runner for spec/code runs; None = the story has no refs)
        self.refs_dir: Path | None = None
        # prototype branch of the story (set by the runner); None = main-bound
        self.target_branch: str | None = None
        self.memcap_hit = False  # the last run/run_mutation exec hit the memory cap
        self._logged = False
        self._claimed = False
        self._closed = False
        self._in_exec = False  # a run() exec is in flight (close() then reaps)
        # the in-flight headless run (config dir, literals, config), for the
        # transcript copy on cancel/kill
        self._headless: tuple[str, tuple[str, ...], headless.HeadlessConfig] | None = None
        # pod name -> the side work its last scan found (the runner drains it)
        self.side_work: dict[str, list[SideWork]] = {}

    # -- fallback plumbing

    def _log_line(self, text: str) -> None:
        if self._story_log is not None:
            try:
                self._story_log(text)
            except Exception:  # noqa: BLE001 - a log line never fails a run
                log.debug("story log line failed", exc_info=True)

    def _devnode_wait(self, started: bool) -> None:
        if self._on_devnode_wait is not None:
            try:
                self._on_devnode_wait(started)
            except Exception:  # noqa: BLE001 - a callback error never fails a run
                log.debug("dev-node wait callback failed", exc_info=True)

    def _pod_event(self, kind: str, data: dict[str, Any]) -> None:
        if self._on_pod_event is not None:
            try:
                self._on_pod_event(kind, data)
            except Exception:  # noqa: BLE001 - a callback error never fails a run
                log.debug("pod event callback failed", exc_info=True)

    def fallback(self, cause: str, message: str) -> PodUnavailable:
        """Disable the pod path for the rest of the run; return the exception
        to raise (the pod is deleted first)."""
        warn_once(cause, message)
        if not self.disabled:
            self.disabled = True
            self.unavailable_reason = message
            then = "the run waits" if self.mode == "pod" else "running in-process"
            self._log_line(f"[verify] worker pod unavailable ({message}); {then}\n")
        self._delete_pod(reason=f"fallback:{cause}")
        return PodUnavailable(message)

    def _api(self) -> KubeApi:
        if self._kube is None:
            factory = self._kube_factory or _kube_factory
            try:
                self._kube = factory()
            except Exception as e:  # noqa: BLE001
                raise self.fallback("client", f"kubernetes client unavailable: {e}") from e
        return self._kube

    # -- lifecycle

    def prepare(self) -> None:
        with self._lock:
            if self.disabled:
                raise PodUnavailable("pod path disabled for this run")
            if self.pod_name is not None and self.node_name is not None:
                return
            kube = self._api()
            if self.pod_name is None:
                self._create(kube)
            self._wait_running(kube)

    def prepare_in_wait(self) -> None:
        """`prepare()` for a story that waits for pod room. A cancel cannot
        stop the thread, so a pod made after `close()` is deleted here."""
        if self._closed:
            raise PodUnavailable("executor closed")
        self.prepare()
        if self._closed:
            self._delete_pod(reason="close")
            raise PodUnavailable("executor closed")

    def drop_if_ended(self, needed_s: float | None = None) -> bool:
        """Delete the pod when it is gone or has ended, or (with `needed_s`)
        when less than that is left before its deadline; the next `prepare()`
        creates a new one. True = dropped. A failing read keeps the pod."""
        with self._lock:
            name, kube = self.pod_name, self._kube
            if self._closed or self.disabled or name is None or kube is None:
                return False
            try:
                state = kube.read_pod(name)
            except Exception as e:  # noqa: BLE001 - the next exec decides
                log.warning("reading worker pod %s failed: %s", name, _kube_error(e))
                return False
            ended = state is None or state.get("phase") in ("Failed", "Succeeded")
            if not ended:
                if needed_s is None or self._created_at is None:
                    return False
                age = self._clock() - self._created_at
                if pod_deadline(self.settings, self.mode) - age >= needed_s:
                    return False
            self._delete_pod(reason="ended_in_wait")
            return True

    def return_in_wait(
        self, tree: str, still_waiting: Callable[[], bool], *, blocking: bool = True
    ) -> tuple[bool, str]:
        """Give the pod back during a long test-slot wait: (returned, reason).
        A synced `pod` mode pod can hold work of its own, so it must show
        exactly `tree`, no stash and no other worktree; any error keeps it.
        Without `blocking` a running command gives RETURN_BUSY, and only a pod
        in phase Running is taken."""
        if not self._lock.acquire(blocking=blocking):
            return False, RETURN_BUSY
        try:
            if self._closed or self.disabled or self.pod_name is None or self._kube is None:
                return False, "no live pod"
            if not blocking:
                # an ended pod frees no quota
                try:
                    state = self._kube.read_pod(self.pod_name)
                except Exception as e:  # noqa: BLE001 - when in doubt the pod stays
                    log.warning("reading worker pod %s failed: %s", self.pod_name, _kube_error(e))
                    return False, RETURN_NOT_RUNNING
                if state is None or state.get("phase") != "Running":
                    return False, RETURN_NOT_RUNNING
            try:
                if self.mode == "pod" and self._synced_sha is not None:
                    if self._tree_of(REPO_DIR) != tree:
                        return False, "the pod's files differ from the story branch"
                    if self.git("stash", "list").strip():
                        return False, "the pod holds a stash"
                    listing = self.git("worktree", "list", "--porcelain").splitlines()
                    if sum(x.startswith("worktree ") for x in listing) != 1:
                        return False, "the pod holds another worktree"
                if not still_waiting():
                    return False, "the wait ended"
                self._delete_pod(reason="returned_in_wait")
            except Exception as e:  # noqa: BLE001 - when in doubt the pod stays
                return False, f"check failed: {e}"
            return True, "returned"
        finally:
            self._lock.release()

    def _setting(self, key: str) -> str:
        return self.settings.get(key) or DEFAULTS[key]

    def _cap_kib(self) -> int:
        return parse_memory_bytes(self._setting("worker_test_memory_cap")) // 1024

    def _memcap_result(self, rc: int, err: str, cap_kib: int) -> tuple[int, str]:
        """Fold the watcher's sentinels out of `err`: (rc, err + cap lines);
        sets `memcap_hit` and forces a nonzero rc."""
        err, notes = split_memcap(err, cap_kib)
        if notes:
            self.memcap_hit = True
            err = "\n".join([err, *notes]) if err.strip() else "\n".join(notes)
            rc = rc or 1
        return rc, err

    def _create(self, kube: KubeApi) -> None:
        name = f"fubala-verify-{re.sub('[^a-z0-9]', '', self.story_id.lower())[:12]}-" + (
            secrets.token_hex(3)
        )
        image_tag = (self.settings.get("worker_image") or "").strip()
        body = build_pod_spec(
            name=name,
            story_id=self.story_id,
            image=f"{worker_image_repo()}:{image_tag}",
            story_label=story_label(),
            dev_node_label=dev_node_label(),
            require_dev_node=(fallback_cap(self.settings) == 0),
            owner_name=os.environ.get("POD_NAME", ""),
            owner_uid=os.environ.get("POD_UID", ""),
            node_name=backend_node(),
            deadline_seconds=pod_deadline(self.settings, self.mode),
            cpu_request=self._setting("worker_cpu_request"),
            cpu_limit=self._setting("worker_cpu_limit"),
            memory_request=self._setting("worker_memory_request"),
            memory_limit=self._setting("worker_memory_limit"),
        )
        note = quota_preflight(
            kube, self._setting("worker_memory_limit"), self._setting("worker_memory_request")
        )
        if note:
            raise QuotaFull(note)
        try:
            kube.create_pod(body)
        except Exception as e:  # noqa: BLE001 - 403 or any API error
            raise self.fallback("create", f"creating the worker pod failed: {e}") from e
        self.pod_name = name
        self._created_at = self._clock()
        self._running_at = None
        self._synced_sha = None
        with _LIVE_LOCK:
            _LIVE[self.story_id] = self
        self._pod_event("pod_created", {"pod": name})
        newest, stale = worker_tags.staleness(image_tag)
        if stale:
            self._pod_event(
                "worker_image_stale",
                {"pod": name, "current": image_tag, "newest": newest},
            )

    def _end_pending_wait(self) -> None:
        wait, self._pending_wait = self._pending_wait, None
        if wait is not None:
            pod, began = wait
            self._pod_event(
                "pod_wait_end",
                {"pod": pod, "wait_kind": "pending", "wait_s": round(self._clock() - began, 3)},
            )

    def _wait_running(self, kube: KubeApi) -> None:
        assert self.pod_name is not None
        self._pending_wait = (self.pod_name, self._clock())
        self._pod_event("pod_wait_start", {"pod": self.pod_name, "wait_kind": "pending"})
        try:
            self._poll_running(kube)
        finally:
            self._end_pending_wait()

    def _poll_running(self, kube: KubeApi) -> None:
        assert self.pod_name is not None
        started = self._clock()
        required = fallback_cap(self.settings) == 0 and bool(dev_node_label())
        limit = pending_limit(self.settings)
        beats = 0
        wait_sent = False
        while True:
            try:
                state = kube.read_pod(self.pod_name)
            except Exception as e:  # noqa: BLE001
                raise self.fallback("api", f"reading the worker pod failed: {e}") from e
            if state is None:
                raise self.fallback("gone", "the worker pod disappeared")
            phase = state.get("phase")
            node = state.get("node") or ""
            if node and node == backend_node() and not self._claimed:
                cap = fallback_cap(self.settings)
                if not try_claim_fallback(self.story_id, cap, kube):
                    self._end_pending_wait()
                    self._delete_pod(reason="cap_full")
                    raise FallbackCapFull(f"fallback cap {cap} reached on {node}")
                self._claimed = True
            if phase == "Running":
                self.node_name = state.get("node") or ""
                self._running_at = self._clock()
                self._pod_event(
                    "pod_running",
                    {
                        "pod": self.pod_name,
                        "node": self.node_name,
                        "create_to_running_s": (
                            round(self._running_at - self._created_at, 3)
                            if self._created_at is not None
                            else None
                        ),
                    },
                )
                if not self._logged:
                    self._logged = True
                    kind = "backend node" if self.node_name == backend_node() else "dev node"
                    self._log_line(
                        f"[verify] verify pod {self.pod_name} on node {self.node_name} ({kind})\n"
                    )
                if wait_sent:
                    self._devnode_wait(False)
                return
            if phase in ("Failed", "Succeeded"):
                raise self.fallback("ended", f"the worker pod ended early ({phase})")
            if required:
                waited = self._clock() - started
                if waited >= limit:
                    self._end_pending_wait()
                    self._delete_pod(reason="pending_limit")
                    raise FallbackCapFull(
                        f"worker pod still Pending after worker_pending_limit_s={limit}s"
                    )
                if not wait_sent and not node and phase == "Pending" and waited >= 60:
                    wait_sent = True
                    self._devnode_wait(True)
                if waited // 300 > beats:
                    beats = int(waited // 300)
                    self._log_line(
                        f"[verify] worker pod {self.pod_name} Pending: "
                        f"waiting for the dev node ({int(waited // 60)} min)\n"
                    )
            elif self._clock() - started >= PENDING_LIMIT:
                raise self.fallback(
                    "pending", f"the worker pod was still Pending after {PENDING_LIMIT:.0f}s"
                )
            self._sleep(2.0)

    def _delete_pod(self, *, reason: str = "unknown") -> None:
        with self._state:
            name, self.pod_name, self.node_name = self.pod_name, None, None
            self._synced_sha = None
        self._claimed = False
        release_fallback(self.story_id)
        with _LIVE_LOCK:
            if _LIVE.get(self.story_id) is self:
                _LIVE.pop(self.story_id, None)
        if name is not None:
            self._pod_event("pod_deleted", {"pod": name, "reason": reason})
        if name is None or self._kube is None:
            return
        try:
            self._kube.delete_pod(name)
        except Exception:  # noqa: BLE001 - the ownerReference and the sweep catch leftovers
            log.warning("deleting worker pod %s failed", name, exc_info=True)

    def close(self) -> None:
        # deliberately not under self._lock: an in-flight run()/sync holds it
        # for the whole exec, and cancel must delete the pod right away (the
        # blocked exec then fails and falls back). An in-flight headless run
        # is killed in-pod first and its transcript copied (bounded), so the
        # session stays inspectable after a cancel.
        self._closed = True
        active = self._headless
        if active is not None:
            self.kill()
            config_dir, literals, config = active
            self._keep_transcript(config_dir, config, literals, CLOSE_TRANSCRIPT_TIMEOUT)
        if active is not None or self._in_exec:
            if active is None:
                self.kill()
            # what the killed exec left behind (pod deletion stays the backstop)
            self._reap("cancel", active[1] if active else (), CLOSE_REAP_TIMEOUT)
        self._delete_pod(reason="close")

    def _reap(
        self, reason: str, literals: tuple[str, ...] = (), timeout: float = REAP_TIMEOUT
    ) -> None:
        """Kill whatever the last exec left in the pod and report it as story
        events. Bounded; every failure is logged and swallowed."""
        name, kube = self.pod_name, self._kube
        if name is None or kube is None:
            return
        try:
            rc, out, _err = kube.exec(name, ["sh", "-c", REAP_SCRIPT], None, None, timeout)
            if rc != 0:
                log.warning("reaping worker pod %s exited %s", name, rc)
                return
            procs.report(self.story_id, reason, parse_reap_output(out, literals))
        except Exception:  # noqa: BLE001 - reaping never changes a run's result
            log.warning("reaping worker pod %s failed", name, exc_info=True)

    # -- exec

    def _exec(
        self,
        argv: list[str],
        stdin: bytes | None,
        timeout: float,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        name, kube = self.pod_name, self._kube
        if name is None or kube is None:  # closed (cancel/kill) under our feet
            raise self.fallback("closed", "the worker pod was closed")
        try:
            return kube.exec(name, argv, stdin, on_output, timeout)
        except TimeoutError as e:
            raise ExecTimeout(str(e)) from e
        except Exception as e:  # noqa: BLE001 - transport failure
            raise self.fallback("exec", f"exec in the worker pod failed: {e}") from e

    def sync_workspace(
        self, workspace: Path, reset_to: str | None = None, merge_head: str | None = None
    ) -> None:
        """Ship the worktree state (uncommitted and untracked included).
        `reset_to` (headless): `git reset -q` the pod to it afterwards."""
        with self._lock:
            self.prepare()
            target_ref = (
                workspaces.pod_target_ref(workspace, self.story_id)
                if self._synced_sha is None
                else None
            )
            default_ref = (
                workspaces.pod_default_ref(workspace, self.story_id)
                if self._synced_sha is None
                else None
            )
            try:
                bundle, sha = workspaces.snapshot_bundle(
                    workspace,
                    self.story_id,
                    since=self._synced_sha,
                    extra_parent=merge_head,
                    target_ref=target_ref,
                    default_ref=default_ref,
                )
            except workspaces.WorkspaceError as e:
                raise self.fallback("bundle", f"snapshot bundle failed: {e}") from e
            payload = f"{len(bundle)}\n".encode() + bundle
            argv = [
                "sh", "-c", SYNC_SCRIPT, "_",
                f"{workspaces.SNAPSHOT_REF_PREFIX}{self.story_id}", sha,
            ]  # fmt: skip
            if reset_to or target_ref or default_ref:
                argv.append(reset_to or "")
            if target_ref or default_ref:
                argv.append(target_ref or "")
            if default_ref:
                argv.append(default_ref)
            try:
                rc, _out, err = self._exec(argv, payload, 120.0 + len(bundle) / 1e6)
            except ExecTimeout as e:
                raise self.fallback("sync", f"workspace sync timed out: {e}") from e
            if rc != 0:
                raise self.fallback("sync", f"workspace sync failed (rc {rc}): {err[-300:]}")
            first_sync = self._synced_sha is None
            self._synced_sha = sha
            if first_sync and self.pod_name is not None and self._created_at is not None:
                now = self._clock()
                self._pod_event(
                    "pod_synced",
                    {
                        "pod": self.pod_name,
                        "running_to_synced_s": (
                            round(now - self._running_at, 3)
                            if self._running_at is not None
                            else None
                        ),
                        "cold_start_s": round(now - self._created_at, 3),
                    },
                )

    def run(
        self,
        command: str,
        cwd_rel: str,
        env: dict[str, str] | None,
        timeout: float,
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str]:
        # `env` is ignored on purpose: the pod env is the explicit allowlist
        # of the spec, nothing from the backend travels in
        with self._lock:
            self.prepare()
            self._exec_n += 1
            cwd = f"{REPO_DIR}/{cwd_rel}".rstrip("/") if cwd_rel else REPO_DIR
            cap_kib = self._cap_kib()
            argv = exec_argv(command, cwd, timeout, self._exec_n, cap_kib)
            self.memcap_hit = False
            emit = on_output or self._on_output
            self._in_exec = True
            try:
                if on_output is None and self._on_output_start is not None:
                    self._on_output_start()
                rc, out, err = self._exec(argv, None, timeout + EXEC_MARGIN, emit)
            except ExecTimeout:
                # the outer bound expired: delete the pod (a later call gets a
                # fresh one) and report today's timeout result
                warn_once("exec-timeout", "an exec outlived its bound; pod deleted")
                self._reap("timeout")
                self._delete_pod()
                return 124, f"verify timed out after {timeout}s"
            finally:
                self._in_exec = False
            self._reap("timeout" if rc == 124 else "round_end")
        rc, err = self._memcap_result(rc, err, cap_kib)
        output = out[-MAX_OUTPUT:]
        if err.strip():
            output += f"\nstderr:\n{err[-MAX_OUTPUT:]}"
        if rc == 124:
            output += f"\nverify timed out after {timeout}s"
        return rc, output

    # -- headless (run_executor=pod)

    def _exec_started(
        self,
        argv: list[str],
        stdin: bytes | None,
        timeout: float,
        literals: tuple[str, ...],
        on_output: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        """An exec after the headless run started: failures are PodRunLost
        (never a fallback), every text redacted of the secret literal."""
        name, kube = self.pod_name, self._kube
        if name is None or kube is None or self._closed:
            raise PodRunLost("the worker pod was closed")
        try:
            return kube.exec(name, argv, stdin, on_output, timeout)
        except TimeoutError as e:
            raise ExecTimeout(headless._redact(str(e), literals)) from None
        except Exception as e:  # noqa: BLE001 - transport failure
            if is_stopped_container_error(e):
                msg = stopped_container_message(kube, name)
                raise PodRunLost(headless._redact(msg, literals)) from None
            raise PodRunLost(headless._redact(f"exec failed: {e}", literals)) from None

    def git(self, *args: str, ok_codes: tuple[int, ...] = ()) -> str:
        """`git -C /work/repo ...` in the pod (workspaces.GitFn)."""
        literals = self._headless[1] if self._headless else ()
        try:
            rc, out, err = self._exec_started(["git", "-C", REPO_DIR, *args], None, 120.0, literals)
        except ExecTimeout as e:
            raise PodRunLost(f"git {' '.join(args[:2])} timed out: {e}") from None
        if rc != 0 and rc not in ok_codes:
            raise workspaces.WorkspaceError(
                f"git {' '.join(args[:2])}: {headless._redact(err, literals).strip()[:300]}"
            )
        return out

    def _keep_transcript(
        self,
        config_dir: str,
        config: headless.HeadlessConfig,
        literals: tuple[str, ...],
        timeout: float = 60.0,
    ) -> Path | None:
        """`cat` the round's newest session JSONL (size-capped) out of the
        pod and keep it like the local path does. Best effort."""
        if not config.artifacts_dir:
            return None
        name, kube = self.pod_name, self._kube
        if name is None or kube is None:
            return None
        argv = ["sh", "-c", TRANSCRIPT_SCRIPT, "_", config_dir, str(TRANSCRIPT_CAP)]
        try:
            rc, out, _err = kube.exec(name, argv, None, None, timeout)
        except Exception:  # noqa: BLE001 - the transcript never fails a run
            log.warning("copying the headless transcript out of %s failed", name)
            return None
        if rc != 0:
            return None
        fd, tmp = tempfile.mkstemp(prefix="fubala-pod-transcript-", suffix=".jsonl")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(out)
            return headless.keep_transcript(
                Path(tmp), self.story_id, Path(config.artifacts_dir), literals
            )
        except OSError:
            return None
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _check_target_base(self, base_ref: str | None) -> None:
        """A prototype story's base sha must exist in the pod's clone; fail
        fast instead of diffing against a missing commit."""
        if not self.target_branch or not base_ref:
            return
        try:
            self.git("cat-file", "-e", f"{base_ref}^{{commit}}")
        except workspaces.WorkspaceError as e:
            raise workspaces.WorkspaceError(
                f"pod cannot resolve base {base_ref} of target branch "
                f"{self.target_branch}: {e}"
            ) from None

    def _commit_and_pull(
        self,
        project_root: str,
        workspace: Path,
        start: str,
        commit_message: str,
        on_artefacts: Callable[[list[str]], None] | None,
        literals: tuple[str, ...],
        *,
        base_ref: str | None = None,
        abort_local_merge: bool = False,
        protected: set[str],
    ) -> None:
        """Commit the round in the pod (shared artefact guard), then
        fast-forward the local worktree from a bundle of start..HEAD. The
        pod's main tree is then compared with start..HEAD: on a difference
        commit and pull run once more, after that PodWorkLost."""
        noted = False

        def note_once(paths: list[str]) -> None:
            nonlocal noted
            if not noted and on_artefacts is not None:
                noted = True
                on_artefacts(paths)

        try:
            self._check_target_base(base_ref)
            manifest: dict[str, Version] | None = None
            head = start
            for _attempt in range(2):
                workspaces.commit(
                    project_root,
                    self.story_id,
                    commit_message,
                    note_once,
                    git=self.git,
                    base_ref=base_ref,
                )
                if manifest is None:
                    manifest = self._manifest(start, literals)
                self._pull(workspace, head, literals, abort_local_merge)
                local = dict(
                    parse_raw_diff(
                        workspaces._local_git(workspace)(
                            "diff", "--raw", "--no-abbrev", "--no-renames", "-z", start, "HEAD"
                        )
                    )
                )
                paths = sorted(manifest.keys() | local.keys())
                skip = _ignored_artefacts(paths, protected)
                missing = [
                    p
                    for p in paths
                    if p not in skip
                    and (p not in manifest or p not in local or manifest[p] != local[p])
                ]
                if not missing:
                    return
                head = workspaces.worktree_head(workspace)
            raise PodWorkLost(missing, self._main_patch(start, manifest, protected))
        except workspaces.ArtefactDeletionRefused:
            raise  # a requeue would only repeat the same failure
        except (workspaces.ConflictMarkersRefused, workspaces.WorkSaveFailed):
            # the scan first: it replaces the pod's side-work entry
            self._scan_side_work(start, protected)
            self._keep_pod_tree(start, protected, literals, "refused commit/pull-back")
            raise
        except workspaces.WorkspaceError as e:
            raise PodCommitFailed(headless._redact(str(e), literals)) from None

    def _keep_pod_tree(
        self, start: str, protected: set[str], literals: tuple[str, ...], source: str
    ) -> None:
        """Add the pod tree's patch against `start` to side_work. Best effort."""
        try:
            manifest = self._manifest(start, literals)
            item = SideWork(source, sorted(manifest), self._main_patch(start, manifest, protected))
            self.side_work.setdefault(self.pod_name or "", []).append(item)
        except Exception:  # noqa: BLE001 - never replaces the round's own result
            log.warning("saving the pod tree of %s failed", self.story_id, exc_info=True)

    def _manifest(self, start: str, literals: tuple[str, ...]) -> dict[str, Version]:
        """Every main tree path that differs from `start`; one retry on a
        missing or cut frame, then PodRunLost."""
        problem = ""
        for _attempt in range(2):
            try:
                rc, out, err = self._exec_started(
                    ["sh", "-c", MANIFEST_SCRIPT, "_", start], None, 300.0, literals
                )
                if rc == 0:
                    return dict(parse_raw_diff(parse_manifest_output(out)))
                problem = f"rc {rc}: {headless._redact(err, literals)[-300:]}"
            except (ExecTimeout, ValueError) as e:
                problem = str(e)
        raise PodRunLost(f"listing the pod's changes failed ({problem})")

    def _pull(
        self,
        workspace: Path,
        start: str,
        literals: tuple[str, ...],
        abort_local_merge: bool,
    ) -> None:
        try:
            rc, out, err = self._exec_started(
                ["sh", "-c", PULL_SCRIPT, "_", start], None, 300.0, literals
            )
        except ExecTimeout as e:
            raise PodRunLost(f"pull-back timed out: {e}") from None
        if rc != 0:
            raise PodRunLost(
                f"pull-back failed (rc {rc}): {headless._redact(err, literals)[-300:]}"
            )
        try:
            new, data = parse_pull_output(out)
        except ValueError as e:
            raise PodRunLost(f"pull-back output malformed: {e}") from None
        if data is None:
            return  # HEAD did not move: nothing to pull
        bundle = base64.b64decode(data)
        if abort_local_merge:
            # the pod concluded the merge; the fast-forward lands on a
            # worktree without MERGE_HEAD
            workspaces.abort_merge(
                workspace,
                on_saved=lambda ref: self._pod_event("work_saved", {"ref": ref}),
            )
        workspaces.pull_bundle(workspace, self.story_id, bundle, start, new)

    def _tree_of(self, directory: str) -> str:
        literals = self._headless[1] if self._headless else ()
        rc, out, err = self._exec_started(
            ["sh", "-c", TREE_SCRIPT, "_", directory], None, 300.0, literals
        )
        if rc != 0:
            raise workspaces.WorkspaceError(f"snapshot of {directory} failed: {err[-300:]}")
        return out.strip()

    def _diff_patch(self, base: str, side: str, paths: list[str]) -> str:
        return self.git(
            "--literal-pathspecs", "diff", "--binary", "--no-renames", base, side, "--", *paths
        )

    def _main_patch(
        self, start: str, manifest: dict[str, Version], protected: set[str]
    ) -> str:
        skip = _ignored_artefacts(list(manifest), protected)
        try:
            return self._diff_patch(
                start, self._tree_of(REPO_DIR), [p for p in manifest if p not in skip]
            )
        except Exception as e:  # noqa: BLE001 - the lost work is reported regardless
            log.warning("saving the lost work of %s failed", self.story_id, exc_info=True)
            return f"(patch unavailable: {e})\n"

    # -- side work (read only)

    def _scan_side_work(self, start: str, protected: set[str]) -> None:
        """Remember what stash entries and other worktrees hold. Best effort:
        a scan error is logged and never fails the round."""
        pod = self.pod_name
        if pod is None:
            return
        try:
            self.side_work[pod] = self._find_side_work(start, protected)
        except Exception:  # noqa: BLE001
            log.warning("side-work scan of %s failed", pod, exc_info=True)

    def _find_side_work(self, start: str, protected: set[str]) -> list[SideWork]:
        stashes = self.git("stash", "list", "--format=%H").split()
        listing = self.git("worktree", "list", "--porcelain").splitlines()
        # the first entry is the main tree
        others = [x.removeprefix("worktree ") for x in listing if x.startswith("worktree ")][1:]
        if not stashes and not others:
            return []
        head = self.git("rev-parse", "HEAD").strip()
        main = self._tree_of(REPO_DIR)
        found: list[SideWork] = []
        sources = [(f"stash {s[:12]}", self._stash_parts, s) for s in stashes]
        sources += [(f"worktree {w}", self._worktree_parts, w) for w in others]
        for label, parts_of, ref in sources:
            try:
                paths: list[str] = []
                patch = ""
                for base, side, changes in parts_of(ref, start, head):
                    kept = self._not_in_main(changes, main, head, protected)
                    if kept:
                        paths += kept
                        patch += self._diff_patch(base, side, kept)
                if paths:
                    found.append(SideWork(label, sorted(paths), patch))
            except Exception:  # noqa: BLE001 - one broken source hides no other
                log.warning("side-work scan of %s failed", label, exc_info=True)
        return found

    def _raw_changes(self, base: str, side: str) -> list[tuple[str, Version]]:
        return parse_raw_diff(
            self.git("diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames", "-z", base, side)
        )

    def _stash_parts(
        self, sha: str, start: str, head: str
    ) -> list[tuple[str, str, list[tuple[str, Version]]]]:
        """(base, side, changes): the stash against its own stash^1, plus its
        untracked files (stash^3)."""
        base = f"{sha}^1"
        parts = [(base, sha, self._raw_changes(base, sha))]
        untracked = self.git("rev-parse", "-q", "--verify", f"{sha}^3", ok_codes=(1,)).strip()
        if untracked:
            files = parse_ls_tree(self.git("ls-tree", "-r", "-z", untracked))
            parts.append((base, untracked, list(files.items())))
        return parts

    def _worktree_parts(
        self, path: str, start: str, head: str
    ) -> list[tuple[str, str, list[tuple[str, Version]]]]:
        """The worktree's files against its newest first-parent ancestor that
        start, the main HEAD or a remote ref already has."""
        wt_head = self.git("-C", path, "rev-parse", "HEAD").strip()
        own = self.git(
            "rev-list", "--first-parent", wt_head, "--not", start, head, "--remotes"
        ).split()
        base = wt_head
        if own:
            base = self.git("rev-parse", "-q", "--verify", f"{own[-1]}^1", ok_codes=(1,)).strip()
            base = base or self.git("hash-object", "-t", "tree", "/dev/null").strip()
        side = self._tree_of(path)
        return [(base, side, self._raw_changes(base, side))]

    def _not_in_main(
        self,
        changes: list[tuple[str, Version]],
        main: str,
        head: str,
        protected: set[str],
    ) -> list[str]:
        """Paths whose side version is neither the main tree's nor one of any
        commit reachable from the main HEAD."""
        if not changes:
            return []
        names = [p for p, _v in changes]
        skip = _ignored_artefacts(names, protected)
        current = parse_ls_tree(
            self.git("--literal-pathspecs", "ls-tree", "-r", "-z", main, "--", *names)
        )
        kept: list[str] = []
        for path, version in changes:
            if path in skip or current.get(path) == version:
                continue
            history = self.git(
                "--literal-pathspecs", "log", "-m", "--full-history", "--raw",
                "--no-abbrev", "--no-renames", "-z", "--format=", head, "--", path,
            )  # fmt: skip
            if all(old != version for _p, old in parse_raw_diff(history)):
                kept.append(path)
        return kept

    def run_headless(
        self,
        prompt: str,
        config: headless.HeadlessConfig,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        *,
        workspace: Path,
        project_root: str,
        commit_message: str,
        on_artefacts: Callable[[list[str]], None] | None = None,
        resume: tuple[str, str] | None = None,
        base_ref: str | None = None,
        merge_head: str | None = None,
        resolved: list[str] | tuple[str, ...] = (),
    ) -> headless.HeadlessOutcome:
        """One headless CODE round in the pod.

        `merge_head` (a conflict round: the worktree has a pending merge): the
        pod is synced to the start commit with a clean tree and the merge is
        redone in the pod, so the index has real unmerged stages.

        `resume` = (session id, config dir) of a previous segment that ended
        with a run_tests outcome: the CLI is resumed (`--resume`) in the same
        in-pod config dir. A run_tests outcome carries that dir in
        `config_dir`.

        PodUnavailable before the exec starts (the caller then runs the round
        locally); PodRunLost after it started. On success the round is
        committed in the pod with `commit_message` and the local worktree is
        fast-forwarded to it, so the runner's own commit is a no-op."""
        literals = headless.run_secrets(config)
        with self._lock:
            self.prepare()
            try:
                start = workspaces.worktree_head(workspace)
            except workspaces.WorkspaceError as e:
                raise self.fallback("bundle", f"reading the local HEAD failed: {e}") from e
            local_conflicts: list[str] = []
            if merge_head:
                try:
                    local_conflicts = workspaces._conflicted_paths(workspace)
                except workspaces.WorkspaceError as e:
                    raise self.fallback("bundle", f"reading the conflicts failed: {e}") from e
            self.sync_workspace(workspace, reset_to=start, merge_head=merge_head)
            if merge_head:
                self._redo_merge(start, merge_head, local_conflicts, resolved)
            if self.refs_dir is not None:
                self._push_refs()
                config = dataclasses.replace(config, add_dirs=(REFS_DIR,))
            self._exec_n += 1
            n = self._exec_n
            # any size: the CLI's command line must hold no story text
            prompt_path = f"/work/.exec/{n}.prompt"
            self._spill(prompt_path, prompt.encode())
            # ---- started: from here on no fallback, only PodRunLost
            config_dir = resume[1] if resume else f"{CLAUDE_DIR}/{n}"
            env = headless.pod_child_env(config, config_dir)
            child_argv = _stdin_file_argv(
                prompt_path, headless.child_argv(config, resume[0] if resume else None)
            )
            if config.mcp_config:
                # the graph is built inside the pod (data under /tmp, never in
                # the repo) right before the CLI starts; fail open
                child_argv = code_graph.pod_argv(child_argv, REPO_DIR)
            frame = headless_frame(config.timeout_seconds, env, child_argv)
            argv = ["sh", "-c", HEADLESS_SCRIPT, "_", REPO_DIR, str(n)]
            stream = headless.StreamReader(literals, headless.safe_relay(on_event))
            lines = _LineBuffer(stream.feed)
            self._headless = (config_dir, literals, config)
            started = self._clock()
            timed_out = False
            try:
                try:
                    rc, _out, err = self._exec_started(
                        argv,
                        frame,
                        float(config.timeout_seconds) + EXEC_MARGIN,
                        literals,
                        lines.feed,
                    )
                except ExecTimeout:
                    warn_once("exec-timeout", "a headless exec outlived its bound")
                    timed_out = True
                    rc, err = 124, ""
                    self.kill()
                lines.flush()
                duration_ms = int((self._clock() - started) * 1000)
                if self._closed:
                    raise PodRunLost("the worker pod was closed mid-run")
                transcript = self._keep_transcript(config_dir, config, literals)
                # before the commit: a leftover must not touch the tree mid-commit
                self._reap("timeout" if rc == 124 else "round_end", literals)
            finally:
                self._headless = None
            if rc == 124:
                outcome = headless.timeout_outcome(duration_ms)
            else:
                outcome = headless.map_outcome(
                    exit_code=rc,
                    stderr=err,
                    stream=stream,
                    config=config,
                    duration_ms=duration_ms,
                    transcript_path=transcript,
                )
            outcome.edited_files = list(stream.edited_files)
            # read before the pull, while a pending merge still has MERGE_HEAD
            protected = workspaces._base_tracked(
                project_root, self.story_id, base_ref, Path(workspace)
            )
            if merge_head and outcome.outcome == "transient":
                # limited: the merge is not concluded, so nothing is committed
                self._scan_side_work(start, protected)
                if outcome.edited_files:
                    self._keep_pod_tree(start, protected, literals, "limited conflict round")
                return outcome
            try:
                self._commit_and_pull(
                    project_root,
                    workspace,
                    start,
                    commit_message,
                    on_artefacts,
                    literals,
                    base_ref=base_ref,
                    abort_local_merge=bool(merge_head),
                    protected=protected,
                )
            except PodWorkLost:
                self._scan_side_work(start, protected)
                if timed_out:
                    self._delete_pod()
                raise
            self._scan_side_work(start, protected)
            if timed_out:
                self._delete_pod()  # a later round gets a fresh pod
            if outcome.outcome == "run_tests":
                outcome.config_dir = config_dir
            return outcome

    def _redo_merge(
        self,
        start: str,
        merge_head: str,
        local_conflicts: list[str],
        resolved: list[str] | tuple[str, ...] = (),
    ) -> None:
        """Clean tree at `start`, then the take-in merge again in the pod.
        `resolved` paths were settled and staged on the server (regenerated):
        their synced versions replace the pod's conflicts. A conflict is
        expected (exit 1); other conflict paths than the local merge had fail
        the round (PodRunLost)."""
        try:
            rc, out, err = self._exec(
                ["sh", "-c", MERGE_SCRIPT, "_", start, merge_head], None, 120.0
            )
        except ExecTimeout as e:
            raise PodRunLost(f"redoing the merge in the pod timed out: {e}") from None
        if rc != 0:
            raise PodRunLost(f"redoing the merge in the pod failed (rc {rc}): {err[-300:]}")
        pod_conflicts = sorted(p for p in out.splitlines() if p.strip())
        for path in resolved:
            # the synced snapshot holds the server's staged version
            if self.git("--literal-pathspecs", "ls-tree", self._synced_sha or "", "--", path):
                self.git("--literal-pathspecs", "checkout", self._synced_sha or "", "--", path)
            else:
                self.git("--literal-pathspecs", "rm", "-qf", "--ignore-unmatch", "--", path)
        pod_conflicts = [p for p in pod_conflicts if p not in resolved]
        if pod_conflicts != sorted(local_conflicts):
            raise PodRunLost(
                f"in-pod merge conflicts {pod_conflicts} differ from local "
                f"{sorted(local_conflicts)}"
            )

    def _push_refs(self) -> list[str]:
        """Send the staged refs to REFS_DIR in the pod (before the session
        starts, so a failure is a fallback). Returns the CLI's `--add-dir`
        argv, [] when the run has no refs."""
        if self.refs_dir is None:
            return []
        data = refs.tar_bytes(self.refs_dir)
        try:
            rc, _out, err = self._exec(
                ["sh", "-c", _REFS_SCRIPT], f"{len(data)}\n".encode() + data, 120.0
            )
        except ExecTimeout as e:
            raise self.fallback("refs", f"sending the refs timed out: {e}") from e
        if rc != 0:
            raise self.fallback("refs", f"sending the refs failed (rc {rc}): {err[-300:]}")
        return ["--add-dir", REFS_DIR]

    def _spill(self, path: str, data: bytes) -> None:
        """Write `data` to `path` in the pod (an argv value past SPILL_BYTES
        would hit the kernel's per-argument limit; stdin has none)."""
        try:
            rc, _out, err = self._exec(
                ["sh", "-c", _SPILL_SCRIPT, "_", path],
                f"{len(data)}\n".encode() + data,
                120.0,
            )
        except ExecTimeout as e:
            raise self.fallback("spill", f"writing a prompt file timed out: {e}") from e
        if rc != 0:
            raise self.fallback("spill", f"writing a prompt file failed (rc {rc}): {err[-300:]}")

    def _cli_argv(self, argv: list[str], prompt: str, n: int) -> list[str]:
        """The CLI argv for a pod session: the prompt goes after -p (the
        HEADLESS_SCRIPT child has stdin </dev/null). A prompt or system prompt
        over SPILL_BYTES goes through a file instead (stdin redirect, the file
        removed once open / --system-prompt-file) because one argv entry is capped at 128 KiB."""
        argv = list(argv)
        if "--system-prompt" in argv:
            i = argv.index("--system-prompt") + 1
            system = argv[i].encode()
            if len(system) > SPILL_BYTES:
                path = f"/work/.exec/{n}.system"
                self._spill(path, system)
                argv[i - 1 : i + 1] = ["--system-prompt-file", path]
        raw = prompt.encode()
        if len(raw) <= SPILL_BYTES:
            argv.insert(argv.index("-p") + 1, prompt)
            return argv
        path = f"/work/.exec/{n}.prompt"
        self._spill(path, raw)
        return _stdin_file_argv(path, argv)

    def run_cli_session(
        self,
        argv: list[str],
        env: dict[str, str],
        prompt: str,
        timeout: float,
        workspace: Path,
        token_ceiling: int = 0,
    ) -> tuple[int, str, str]:
        """One non-interactive `claude -p` session (spec phase, built by
        claude_code.build_cli_session) in the pod, against a snapshot of
        `workspace`. Read-only: nothing is committed or pulled back.

        Returns (rc, stdout, stderr) redacted of the token; rc 124 when the
        outer bound expired. PodUnavailable before the exec starts (the caller
        runs the session locally); PodRunLost after it started. With a
        `token_ceiling` the session is killed in the pod once the usage in its
        stream passes it and TokenCeilingHit is raised."""
        secret_keys = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN")
        literals = tuple(v for k, v in env.items() if v and k in secret_keys)
        with self._lock:
            self.prepare()
            if timeout + EXEC_MARGIN > pod_deadline(self.settings, self.mode):
                raise self.fallback("deadline", "the session outlives the pod deadline")
            self.sync_workspace(workspace)
            add_dir = self._push_refs()
            self._exec_n += 1
            n = self._exec_n
            child = self._cli_argv([*argv, *add_dir], prompt, n)
            # ---- started: from here on no fallback, only PodRunLost
            if "--mcp-config" in argv:
                child = code_graph.pod_argv(child, REPO_DIR)
            frame = headless_frame(
                timeout, {**env, "CLAUDE_CONFIG_DIR": f"{CLAUDE_DIR}/{n}"}, child
            )
            exec_argv_ = ["sh", "-c", HEADLESS_SCRIPT, "_", REPO_DIR, str(n)]
            tally = headless.UsageTally()
            on_output = None
            hit = threading.Event()
            if token_ceiling > 0:
                def on_line(line: str) -> None:
                    if tally.feed(line) > token_ceiling and not hit.is_set():
                        hit.set()
                        # off the exec reader, which must keep draining
                        threading.Thread(target=self.kill, daemon=True).start()

                on_output = _LineBuffer(on_line).feed
            self._in_exec = True
            try:
                try:
                    rc, out, err = self._exec_started(
                        exec_argv_, frame, timeout + EXEC_MARGIN, literals, on_output
                    )
                except ExecTimeout:
                    warn_once("exec-timeout", "a CLI session outlived its bound")
                    rc, out, err = 124, "", ""
                    self.kill()
                if self._closed:
                    raise PodRunLost("the worker pod was closed mid-run")
                self._reap("timeout" if rc == 124 else "round_end", literals)
            finally:
                self._in_exec = False
            if hit.is_set():
                raise headless.TokenCeilingHit(tally.tokens)
            if rc == 124:
                self._delete_pod()  # a later session gets a fresh pod
        return rc, headless._redact(out, literals), headless._redact(err, literals)

    def run_mutation(
        self, rel_path: str, mutated_bytes: bytes, command: str, timeout: float
    ) -> tuple[int, str]:
        """One mutation run in the pod: write `mutated_bytes` over `rel_path`
        (a length-prefixed stdin frame), run `command`, and restore the file
        with `git checkout --` in a trap, all in ONE exec. Returns (rc, output tail); rc 124 when
        the timeout expired. The pod must hold the synced snapshot (a
        `run_cli_session` or `sync_workspace` call before). PodUnavailable
        before the exec starts; nothing ever runs locally."""
        with self._lock:
            self.prepare()
            self._exec_n += 1
            n = self._exec_n
            cap_kib = self._cap_kib()
            self.memcap_hit = False
            argv = [
                "sh", "-c", _MUTATE_SCRIPT, "_",
                REPO_DIR, rel_path, add_maxprocesses(command),
                str(max(1, int(math.ceil(timeout)))), str(n),
                MEMCAP_SCRIPT, str(cap_kib),
            ]  # fmt: skip
            self._in_exec = True
            try:
                frame = f"{len(mutated_bytes)}\n".encode() + mutated_bytes
                rc, out, err = self._exec(argv, frame, timeout + EXEC_MARGIN)
            except ExecTimeout:
                warn_once("exec-timeout", "a mutation exec outlived its bound; pod deleted")
                self._reap("timeout")
                self._delete_pod()  # a later call gets a fresh pod and a fresh sync
                return 124, f"mutation run timed out after {timeout}s"
            finally:
                self._in_exec = False
            self._reap("timeout" if rc == 124 else "round_end")
        rc, err = self._memcap_result(rc, err, cap_kib)
        output = out[-MAX_OUTPUT:]
        if err.strip():
            output += f"\nstderr:\n{err[-MAX_OUTPUT:]}"
        return rc, output

    def kill(self) -> None:
        """Graceful in-pod kill of running execs (TERM, KILL after 10s)."""
        name, kube = self.pod_name, self._kube
        if name is None or kube is None:
            return
        try:
            kube.exec(name, ["sh", "-c", KILL_SCRIPT], None, None, 40.0)
        except Exception:  # noqa: BLE001
            log.debug("in-pod kill failed", exc_info=True)

    def heartbeat(self) -> None:
        name, kube = self.pod_name, self._kube
        if name is None or kube is None:
            return
        try:
            kube.exec(name, ["touch", HEARTBEAT], None, None, 20.0)
        except Exception:  # noqa: BLE001 - the next beat (or the fallback) handles it
            log.debug("worker pod heartbeat failed", exc_info=True)


# ---- construction / hooks / sweeps ------------------------------------------------


def build_executor(
    mode: str,
    story_id: str,
    settings: dict[str, Any],
    *,
    story_log: Callable[[str], None] | None = None,
    on_output: Callable[[str], None] | None = None,
    on_output_start: Callable[[], None] | None = None,
    on_devnode_wait: Callable[[bool], None] | None = None,
    on_pod_event: Callable[[str, dict[str, Any]], None] | None = None,
    kube_factory: Callable[[], KubeApi] | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> PodExecutor | None:
    """A PodExecutor for run_executor verify|pod, or None when the run stays
    in-process (mode in_process, or a preflight failure in mode verify: one
    warning per process, one story-log line per run). In mode pod a preflight
    failure raises PodUnavailable: the run waits."""
    if mode not in ("verify", "pod"):
        return None
    if kube_factory is None and _kube_factory is RealKubeApi:
        reason = preflight(str(settings.get("worker_image") or ""))
    else:
        reason = _injected_preflight(settings)
    if reason is not None:
        warn_once(f"preflight:{reason}", reason)
        if mode == "pod":
            if story_log is not None:
                story_log(f"[verify] run_executor=pod but {reason}; the run waits\n")
            raise PodUnavailable(reason)
        if story_log is not None:
            story_log(f"[verify] run_executor={mode} but {reason}; running in-process\n")
        return None
    if mode == "pod" and story_log is not None:
        story_log("run_executor=pod: headless runs in the worker pod\n")
    return PodExecutor(
        story_id,
        settings,
        story_log=story_log,
        on_output=on_output,
        on_output_start=on_output_start,
        on_devnode_wait=on_devnode_wait,
        on_pod_event=on_pod_event,
        kube_factory=kube_factory,
        clock=clock,
        sleep=sleep,
        mode=mode,
    )


def _injected_preflight(settings: dict[str, Any]) -> str | None:
    """With an injected client only the settings/env prerequisites apply."""
    missing = [v for v in ("POD_NAME", "POD_UID", "NODE_NAME") if not os.environ.get(v)]
    if missing:
        return f"{', '.join(missing)} not set in the backend environment"
    if not str(settings.get("worker_image") or "").strip():
        return "worker_image is empty"
    if not worker_image_repo():
        return "FUBALA_WORKER_IMAGE_REPO is not set"
    return None


def _kill_story_pod(story_id: str) -> None:
    with _LIVE_LOCK:
        ex = _LIVE.get(story_id)
    if ex is not None:
        # off-thread: cancel/stop are async paths and the API call may block
        threading.Thread(target=ex.close, daemon=True).start()


SHUTDOWN_CLOSE_DEADLINE_S = 2.0


def close_executors_bounded(executors: Any, deadline_s: float) -> list[str]:
    """Close every executor on its own daemon thread and wait for all of them
    against one deadline. Returns the pod names (story id when there is no
    pod) not confirmed closed; the boot sweep removes those. Never raises.

    Daemon threads, not to_thread/ThreadPoolExecutor: asyncio.run joins the
    default executor at exit and the interpreter joins pool workers, so a
    hung delete would hold the process."""
    try:
        unique: list[Any] = []
        for ex in executors:
            if not any(ex is u for u in unique):
                unique.append(ex)
        failed: dict[int, bool] = {}
        jobs: list[tuple[str, threading.Thread]] = []
        for i, ex in enumerate(unique):
            label = getattr(ex, "pod_name", None) or getattr(ex, "story_id", "?")

            def close(ex: Any = ex, i: int = i) -> None:
                try:
                    ex.close()
                except Exception:  # noqa: BLE001 - reported in the warning below
                    failed[i] = True
                    log.debug("closing executor failed", exc_info=True)

            t = threading.Thread(target=close, daemon=True, name=f"close-{label}")
            t.start()
            jobs.append((str(label), t))
        end = time.monotonic() + max(0.0, deadline_s)
        for _label, t in jobs:
            t.join(max(0.0, end - time.monotonic()))
        left = [label for i, (label, t) in enumerate(jobs) if t.is_alive() or failed.get(i)]
        if left:
            log.warning(
                "worker pods not confirmed deleted within %.1fs, left for the boot sweep: %s",
                deadline_s,
                ", ".join(left),
            )
        return left
    except Exception:  # noqa: BLE001 - shutdown must always proceed
        log.exception("closing executors failed")
        return []


def _kill_all_pods() -> None:
    with _LIVE_LOCK:
        live = list(_LIVE.values())
    close_executors_bounded(live, SHUTDOWN_CLOSE_DEADLINE_S)


procs.set_pod_hooks(_kill_story_pod, _kill_all_pods)


def sweep_pods(running: set[str]) -> list[str]:
    """Delete managed pods whose story is not running here; returns the names.

    Pods of live executors of this process are spared. A no-op outside a
    cluster (no token), so dev boxes and tests stay quiet."""
    if _kube_factory is RealKubeApi and not in_cluster():
        return []
    try:
        kube = _kube_factory()
        pods = kube.list_pods(MANAGED_SELECTOR)
    except Exception:  # noqa: BLE001 - a failed sweep never blocks anything
        log.warning("worker pod sweep could not list pods", exc_info=True)
        return []
    with _LIVE_LOCK:
        spared = {ex.pod_name for ex in _LIVE.values() if ex.pod_name}
    deleted: list[str] = []
    for pod in pods:
        if pod["name"] in spared or pod.get("story") in running:
            continue
        try:
            kube.delete_pod(pod["name"])
            deleted.append(pod["name"])
            log.warning("pod sweep: deleted worker pod %s", pod["name"])
        except Exception:  # noqa: BLE001
            log.warning("pod sweep: deleting %s failed", pod["name"], exc_info=True)
    return deleted


def _kube_error(e: Exception) -> str:
    return f"unreadable: {getattr(e, 'status', None) or type(e).__name__}"


def capacity_snapshot(story_status: Callable[[list[str]], dict[str, str]]) -> dict:
    """The build bottleneck: the namespace quota as used/hard and the count of
    live worker pods per story status. Never raises; a failed read shows as
    "unreadable: <status>". `story_status` maps story ids to their status."""
    if _kube_factory is RealKubeApi and not in_cluster():
        return {"quota": "unreadable: not in cluster", "pods_by_status": {}}
    quota: Any
    by_status: Any
    try:
        kube = _kube_factory()
    except Exception as e:  # noqa: BLE001 - the route always answers
        warn_once("capacity-quota", f"capacity: no kube client: {e}")
        err = _kube_error(e)
        return {"quota": err, "pods_by_status": err}
    try:
        name = quota_name(kube.namespace)
        res = kube.read_resource_quota(name)
        if res is None:
            quota = "unreadable: no status"
        else:
            hard, used = res.get("hard", {}), res.get("used", {})
            quota = {"name": name}
            for key in ("limits.memory", "requests.memory", "pods"):
                if key in hard:
                    quota[key] = {"used": used.get(key), "hard": hard[key]}
    except Exception as e:  # noqa: BLE001
        warn_once("capacity-quota", f"capacity: quota unreadable: {e}")
        quota = _kube_error(e)
    try:
        live = [
            p
            for p in kube.list_pods(MANAGED_SELECTOR)
            if p.get("phase") not in ("Succeeded", "Failed")
        ]
        known = story_status(sorted({p["story"] for p in live if p.get("story")}))
        by_status = {}
        for p in live:
            status = known.get(p.get("story") or "", "unknown")
            by_status[status] = by_status.get(status, 0) + 1
    except Exception as e:  # noqa: BLE001
        warn_once("capacity-pods", f"capacity: pods unreadable: {e}")
        by_status = _kube_error(e)
    return {"quota": quota, "pods_by_status": by_status}


def heartbeat_all() -> None:
    with _LIVE_LOCK:
        live = list(_LIVE.values())
    for ex in live:
        ex.heartbeat()


__all__ = [
    "FallbackCapFull",
    "fallback_cap",
    "local_fallback_disabled",
    "PodExecutor",
    "PodRunLost",
    "PodUnavailable",
    "add_maxprocesses",
    "build_executor",
    "build_pod_spec",
    "release_fallback",
    "sweep_pods",
    "try_claim_fallback",
]
