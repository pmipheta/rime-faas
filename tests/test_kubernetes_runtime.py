from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from kubernetes.client.exceptions import ApiException

from rime_faas.runtime.base import FunctionSpec, RuntimeStartError
from rime_faas.runtime.kubernetes_runtime import (
    KubernetesRuntime,
    build_configmap_manifest,
    build_pod_manifest,
    build_state_pvc_manifest,
    configmap_name,
    parse_kubernetes_logs,
    state_pvc_name,
    worker_label_value,
)

CODE = "def handler(event, context):\n    return {'ok': True}\n"
SHA = "a" * 64
IMAGE = "ghcr.io/acme/fn@sha256:" + "b" * 64


def make_spec(**overrides: object) -> FunctionSpec:
    data: dict[str, object] = {
        "function_id": 7,
        "function_name": "echo",
        "version_id": 11,
        "version": 3,
        "runtime": "python",
        "code": CODE,
        "image": None,
        "sha256": SHA,
        "timeout_seconds": 30.0,
        "idle_ttl_seconds": 60.0,
        "memory_mb": 128,
        "cpu": 0.25,
        "gpu": 0,
        "stateful": False,
        "state_domain": None,
        "env": {"API_KEY": "value"},
    }
    data.update(overrides)
    return FunctionSpec(**data)


class FakeCoreApi:
    def __init__(
        self,
        statuses=None,
        logs_text: str = "",
        preexisting_configmaps: dict | None = None,
        preexisting_pvcs: dict | None = None,
    ) -> None:
        self.statuses = list(statuses or [("Running", True, "10.0.0.5")])
        self.status_index = 0
        self.logs_text = logs_text
        self.configmaps = dict(preexisting_configmaps or {})
        self.pvcs = dict(preexisting_pvcs or {})
        self.pods: dict[str, dict] = {}
        self.created_pods: list[tuple[str, dict]] = []
        self.deleted_pods: list[dict] = []
        self.configmap_creates: list[tuple[str, dict]] = []
        self.pvc_creates: list[tuple[str, dict]] = []
        self.log_calls: list[dict] = []
        self.selectors: list[str | None] = []
        self.status_reads = 0

    def create_namespaced_config_map(self, namespace, body):
        self.configmap_creates.append((namespace, body))
        name = body["metadata"]["name"]
        if name in self.configmaps:
            raise ApiException(status=409, reason="AlreadyExists")
        self.configmaps[name] = body
        return body

    def create_namespaced_persistent_volume_claim(self, namespace, body):
        self.pvc_creates.append((namespace, body))
        name = body["metadata"]["name"]
        if name in self.pvcs:
            raise ApiException(status=409, reason="AlreadyExists")
        self.pvcs[name] = body
        return body

    def create_namespaced_pod(self, namespace, body):
        name = body["metadata"]["name"]
        self.pods[name] = body
        self.created_pods.append((namespace, body))
        return SimpleNamespace(metadata=SimpleNamespace(name=name))

    def read_namespaced_pod_status(self, name, namespace):
        if name not in self.pods:
            raise ApiException(status=404, reason="NotFound")
        self.status_reads += 1
        index = min(self.status_index, len(self.statuses) - 1)
        self.status_index += 1
        phase, ready, pod_ip = self.statuses[index]
        container_statuses = [SimpleNamespace(ready=ready)] if phase == "Running" else []
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name),
            status=SimpleNamespace(
                phase=phase,
                pod_ip=pod_ip,
                container_statuses=container_statuses,
            ),
        )

    def delete_namespaced_pod(self, name, namespace, grace_period_seconds=0):
        self.deleted_pods.append(
            {"name": name, "namespace": namespace, "grace": grace_period_seconds}
        )
        self.pods.pop(name, None)
        return SimpleNamespace()

    def list_namespaced_pod(self, namespace, label_selector=None):
        self.selectors.append(label_selector)
        items = []
        for name, body in self.pods.items():
            labels = body.get("metadata", {}).get("labels", {})
            matches = True
            if label_selector:
                for part in label_selector.split(","):
                    if "=" not in part:
                        continue
                    key, value = part.split("=", 1)
                    if labels.get(key) != value:
                        matches = False
                        break
            if matches:
                items.append(SimpleNamespace(metadata=SimpleNamespace(name=name)))
        return SimpleNamespace(items=items)

    def read_namespaced_pod_log(self, **kwargs):
        self.log_calls.append(kwargs)
        return self.logs_text


def make_runtime(api: FakeCoreApi, **overrides: object) -> KubernetesRuntime:
    settings: dict[str, object] = {
        "runtime_image": "rime/runtime-python:test",
        "namespace": "rime",
        "core_api": api,
        "startup_timeout": 1.0,
        "poll_interval": 0.002,
    }
    settings.update(overrides)
    return KubernetesRuntime(**settings)


def ts(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def test_python_pod_manifest_is_hardened_and_mounted() -> None:
    pod = build_pod_manifest(
        make_spec(),
        "worker-a",
        runtime_image="rime/runtime-python:test",
        pod_name="rime-echo-12345678",
    )
    assert pod["metadata"]["name"] == "rime-echo-12345678"
    assert pod["metadata"]["namespace"] == "rime"
    labels = pod["metadata"]["labels"]
    assert labels["app.kubernetes.io/managed-by"] == "rime"
    assert labels["rime.io/worker-id"] == "worker-a"
    assert labels["rime.io/function"] == "echo"
    assert labels["rime.io/version"] == "11"
    assert pod["metadata"]["annotations"]["rime.io/worker-id"] == "worker-a"
    spec = pod["spec"]
    assert spec["restartPolicy"] == "Never"
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"] == {"fsGroup": 10001}
    container = spec["containers"][0]
    assert container["image"] == "rime/runtime-python:test"
    assert container["imagePullPolicy"] == "IfNotPresent"
    assert container["ports"] == [{"name": "http", "containerPort": 8080}]
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env == {"API_KEY": "value", "RIME_FUNCTION_DIR": "/app/function"}
    assert container["resources"] == {
        "requests": {"cpu": "0.25", "memory": "128Mi"},
        "limits": {"cpu": "0.25", "memory": "128Mi"},
    }
    security = container["securityContext"]
    assert security["runAsNonRoot"] is True
    assert security["runAsUser"] == 10001
    assert security["runAsGroup"] == 10001
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"] == {"drop": ["ALL"]}
    mounts = {item["name"]: item for item in container["volumeMounts"]}
    assert mounts["function-code"]["mountPath"] == "/app/function"
    assert mounts["function-code"]["readOnly"] is True
    assert mounts["tmp"]["mountPath"] == "/tmp"
    volumes = {item["name"]: item for item in spec["volumes"]}
    assert volumes["function-code"]["configMap"]["name"] == configmap_name(make_spec())
    assert volumes["function-code"]["configMap"]["items"] == [
        {"key": "handler.py", "path": "handler.py"}
    ]
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Mi"}
    probe = container["readinessProbe"]
    assert probe["httpGet"] == {"path": "/healthz", "port": 8080}
    assert probe["failureThreshold"] == 5


def test_image_pod_manifest_gpu_state_env_and_pull_secrets() -> None:
    spec = make_spec(
        runtime="image",
        code=None,
        image=IMAGE,
        memory_mb=512,
        cpu=2.0,
        gpu=2,
        stateful=True,
        state_domain="local",
        env={"ZED": "last", "ALPHA": "first"},
    )
    pod = build_pod_manifest(
        spec,
        "worker-gpu",
        runtime_image="unused",
        image_pull_secrets=["regcred"],
        gpu_runtime_class="nvidia",
        pod_name="rime-image-xyz",
    )
    pod_spec = pod["spec"]
    assert "securityContext" not in pod_spec
    assert pod_spec["imagePullSecrets"] == [{"name": "regcred"}]
    assert pod_spec["runtimeClassName"] == "nvidia"
    container = pod_spec["containers"][0]
    assert container["image"] == IMAGE
    env = {item["name"]: item["value"] for item in container["env"]}
    assert env == {"ALPHA": "first", "ZED": "last"}
    assert container["resources"] == {
        "requests": {"cpu": "2.0", "memory": "512Mi"},
        "limits": {
            "cpu": "2.0",
            "memory": "512Mi",
            "nvidia.com/gpu": "2",
        },
    }
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }
    assert "readOnlyRootFilesystem" not in container["securityContext"]
    mounts = {item["name"]: item for item in container["volumeMounts"]}
    assert mounts["state"]["mountPath"] == "/state"
    assert "function-code" not in mounts
    volumes = {item["name"]: item for item in pod_spec["volumes"]}
    assert volumes["state"]["persistentVolumeClaim"]["claimName"] == "rime-state-echo"
    assert "function-code" not in volumes


def test_configmap_and_pvc_manifests() -> None:
    spec = make_spec(stateful=True, state_domain="local")
    cm = build_configmap_manifest(spec, "rime")
    assert cm["metadata"]["name"] == f"rime-code-11-{SHA[:10]}"
    assert cm["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "rime"
    assert cm["data"] == {"handler.py": CODE}
    pvc = build_state_pvc_manifest(spec, "rime", "2Gi")
    assert pvc["metadata"]["name"] == "rime-state-echo"
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["resources"]["requests"]["storage"] == "2Gi"
    with pytest.raises(ValueError):
        build_state_pvc_manifest(make_spec(), "rime", "1Gi")
    with pytest.raises(ValueError):
        build_configmap_manifest(make_spec(runtime="image", code=None, image=IMAGE))


def test_worker_label_values_are_valid_and_bounded() -> None:
    assert worker_label_value("worker-a") == "worker-a"
    cleaned = worker_label_value("Worker_One!")
    assert len(cleaned) <= 63
    assert cleaned[0].isalnum() and cleaned[-1].isalnum()
    assert cleaned == worker_label_value("Worker_One!")
    assert worker_label_value("!!!") != ""
    assert len(worker_label_value("x" * 200)) <= 63
    assert worker_label_value("a_b") != worker_label_value("a-b")


async def test_create_instance_waits_for_pod_ready_and_returns_ip() -> None:
    api = FakeCoreApi(
        statuses=[
            ("Pending", False, None),
            ("Pending", False, None),
            ("Running", True, "10.0.0.5"),
        ]
    )
    runtime = make_runtime(api)
    instance = await runtime.create_instance(make_spec(), "worker-a")
    assert instance.base_url == "http://10.0.0.5:8080"
    assert instance.instance_id.startswith("rime-echo-")
    assert len(api.configmap_creates) == 1
    assert len(api.created_pods) == 1
    namespace, manifest = api.created_pods[0]
    assert namespace == "rime"
    assert manifest["metadata"]["labels"]["rime.io/worker-id"] == "worker-a"
    assert api.status_reads == 3
    assert len(api.pods) == 1

    await runtime.cleanup_worker("worker-a")
    assert api.selectors == ["app.kubernetes.io/managed-by=rime,rime.io/worker-id=worker-a"]
    assert api.deleted_pods[-1]["grace"] == 0
    assert api.pods == {}
    await instance.stop()


async def test_existing_configmap_and_pvc_conflicts_are_tolerated() -> None:
    spec = make_spec(stateful=True, state_domain="local")
    api = FakeCoreApi(
        preexisting_configmaps={configmap_name(spec): {"existing": True}},
        preexisting_pvcs={state_pvc_name(spec): {"existing": True}},
    )
    runtime = make_runtime(api)
    instance = await runtime.create_instance(spec, "worker-a")
    assert instance.base_url == "http://10.0.0.5:8080"
    assert len(api.configmap_creates) == 1
    assert len(api.pvc_creates) == 1
    assert len(api.created_pods) == 1


async def test_image_function_does_not_create_configmap() -> None:
    api = FakeCoreApi()
    runtime = make_runtime(api)
    spec = make_spec(runtime="image", code=None, image=IMAGE)
    instance = await runtime.create_instance(spec, "worker-a")
    assert instance.base_url == "http://10.0.0.5:8080"
    assert api.configmap_creates == []
    assert api.pvc_creates == []
    assert api.created_pods[0][1]["spec"]["containers"][0]["image"] == IMAGE


async def test_startup_failure_deletes_pod_and_reports_logs() -> None:
    now = time.time()
    api = FakeCoreApi(
        statuses=[("Pending", False, None), ("Failed", False, None)],
        logs_text=ts(now) + " container crashed badly\n",
    )
    runtime = make_runtime(api, startup_timeout=1.0)
    with pytest.raises(RuntimeStartError) as error:
        await runtime.create_instance(make_spec(), "worker-a")
    message = str(error.value)
    assert "Failed" in message
    assert "container crashed badly" in message
    assert api.pods == {}
    assert len(api.deleted_pods) == 1
    assert api.deleted_pods[0]["name"] == api.created_pods[0][1]["metadata"]["name"]


async def test_startup_timeout_deletes_pod() -> None:
    api = FakeCoreApi(statuses=[("Pending", False, None)])
    runtime = make_runtime(api, startup_timeout=0.03, poll_interval=0.005)
    with pytest.raises(RuntimeStartError, match="did not become ready"):
        await runtime.create_instance(make_spec(), "worker-a")
    assert api.pods == {}
    assert len(api.deleted_pods) == 1


async def test_cancelled_startup_deletes_pod() -> None:
    api = FakeCoreApi(statuses=[("Pending", False, None)])
    runtime = make_runtime(api, startup_timeout=5.0, poll_interval=0.01)
    task = asyncio.create_task(runtime.create_instance(make_spec(), "worker-a"))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert api.pods == {}
    assert len(api.deleted_pods) == 1


async def test_logs_since_parses_filters_and_passes_since_seconds() -> None:
    t1 = 1_767_225_601.0
    api = FakeCoreApi(statuses=[("Running", True, "10.0.0.5")])
    runtime = make_runtime(api)
    instance = await runtime.create_instance(make_spec(), "worker-a")
    api.logs_text = (
        ts(t1) + " old line\n" + ts(t1 + 2) + " new line\n" + "continuation without timestamp\n"
    )
    entries = await instance.logs_since(t1 + 1.0)
    assert [(entry.stream, entry.line) for entry in entries] == [
        ("stdout", "new line\ncontinuation without timestamp")
    ]
    assert entries[0].ts == pytest.approx(t1 + 2, abs=1e-3)
    call = api.log_calls[-1]
    assert call["name"] == instance.instance_id
    assert call["namespace"] == "rime"
    assert call["timestamps"] is True
    assert isinstance(call["since_seconds"], int) and call["since_seconds"] >= 1
    assert call["tail_lines"] == 5000


async def test_logs_since_propagates_missing_pod_errors() -> None:
    api = FakeCoreApi(statuses=[("Running", True, "10.0.0.5")])
    runtime = make_runtime(api)
    instance = await runtime.create_instance(make_spec(), "worker-a")

    def missing(**kwargs):
        raise ApiException(status=404, reason="NotFound")

    api.read_namespaced_pod_log = missing
    with pytest.raises(ApiException) as error:
        await instance.logs_since(0.0)
    assert error.value.status == 404


def test_parse_kubernetes_logs_handles_old_lines_and_continuations() -> None:
    t1 = 1_767_225_601.0
    text = ts(t1) + " first\nsecond\n" + ts(t1 + 10) + " later\n"
    parsed = parse_kubernetes_logs(text, t1 + 5)
    assert [(entry.stream, entry.line) for entry in parsed] == [("stdout", "later")]
    all_entries = parse_kubernetes_logs(text, 0.0)
    assert [(entry.stream, entry.line) for entry in all_entries] == [
        ("stdout", "first\nsecond"),
        ("stdout", "later"),
    ]
