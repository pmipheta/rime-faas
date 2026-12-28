from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
import uuid
from collections.abc import Mapping
from contextlib import suppress
from datetime import datetime
from typing import Any

from rime_faas.config import ConfigurationError
from rime_faas.runtime.base import FunctionSpec, LogEntry, RuntimeStartError

_LOG_PREFIX = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\s?(.*)$"
)
_CODE_MOUNT = "/app/function"
_STATE_MOUNT = "/state"


def worker_label_value(worker_id: str) -> str:
    raw = str(worker_id)
    cleaned = re.sub(r"[^a-z0-9_.-]+", "-", raw.lower())
    cleaned = re.sub(r"^[^a-z0-9]+", "", cleaned)
    cleaned = re.sub(r"[^a-z0-9]+$", "", cleaned)
    if not cleaned:
        cleaned = "worker"
    if cleaned != raw or len(cleaned) > 54:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        cleaned = cleaned[:45].rstrip("-_.") + "-" + digest
    return cleaned[:63]


def configmap_name(spec: FunctionSpec) -> str:
    return f"rime-code-{spec.version_id}-{spec.sha256[:10]}"


def state_pvc_name(spec: FunctionSpec) -> str:
    return f"rime-state-{spec.function_name}"


def _resource_labels(spec: FunctionSpec) -> dict[str, str]:
    return {
        "app.kubernetes.io/managed-by": "rime",
        "rime.io/managed": "true",
        "rime.io/function": spec.function_name,
        "rime.io/version": str(spec.version_id),
    }


def build_configmap_manifest(spec: FunctionSpec, namespace: str = "rime") -> dict[str, Any]:
    if not spec.code:
        raise ValueError("python functions require code")
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": configmap_name(spec),
            "namespace": namespace,
            "labels": {
                **_resource_labels(spec),
                "rime.io/kind": "code",
            },
        },
        "data": {"handler.py": spec.code},
    }


def build_state_pvc_manifest(
    spec: FunctionSpec, namespace: str = "rime", storage: str = "1Gi"
) -> dict[str, Any]:
    if not spec.stateful:
        raise ValueError("state PVC is only valid for stateful functions")
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {
            "name": state_pvc_name(spec),
            "namespace": namespace,
            "labels": {
                **_resource_labels(spec),
                "rime.io/kind": "state",
            },
        },
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "resources": {"requests": {"storage": storage}},
        },
    }


def _cpu_string(cpu: float) -> str:
    return str(cpu)


def build_pod_manifest(
    spec: FunctionSpec,
    worker_id: str,
    *,
    runtime_image: str,
    namespace: str = "rime",
    image_pull_policy: str = "IfNotPresent",
    image_pull_secrets: list[str] | None = None,
    gpu_runtime_class: str | None = None,
    pod_name: str | None = None,
) -> dict[str, Any]:
    name = pod_name or f"rime-{spec.function_name}-{uuid.uuid4().hex[:8]}"
    labels = {
        **_resource_labels(spec),
        "rime.io/worker-id": worker_label_value(worker_id),
    }
    image = runtime_image if spec.runtime == "python" else spec.image
    if not image:
        raise ValueError("function image is missing")

    environment: dict[str, str] = dict(spec.env)
    if spec.runtime == "python":
        environment["RIME_FUNCTION_DIR"] = _CODE_MOUNT
    env = [{"name": key, "value": value} for key, value in sorted(environment.items())]

    resources: dict[str, Any] = {
        "requests": {"cpu": _cpu_string(spec.cpu), "memory": f"{spec.memory_mb}Mi"},
        "limits": {"cpu": _cpu_string(spec.cpu), "memory": f"{spec.memory_mb}Mi"},
    }
    if spec.gpu > 0:
        resources["limits"]["nvidia.com/gpu"] = str(spec.gpu)

    mounts: list[dict[str, Any]] = []
    volumes: list[dict[str, Any]] = []
    if spec.runtime == "python":
        mounts.append({"name": "function-code", "mountPath": _CODE_MOUNT, "readOnly": True})
        mounts.append({"name": "tmp", "mountPath": "/tmp"})
        volumes.append(
            {
                "name": "function-code",
                "configMap": {
                    "name": configmap_name(spec),
                    "items": [{"key": "handler.py", "path": "handler.py"}],
                },
            }
        )
        volumes.append({"name": "tmp", "emptyDir": {"medium": "Memory", "sizeLimit": "64Mi"}})
        security_context: dict[str, Any] = {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
    else:
        security_context = {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
        }
    if spec.stateful:
        mounts.append({"name": "state", "mountPath": _STATE_MOUNT})
        volumes.append(
            {"name": "state", "persistentVolumeClaim": {"claimName": state_pvc_name(spec)}}
        )

    container: dict[str, Any] = {
        "name": "function",
        "image": image,
        "imagePullPolicy": image_pull_policy,
        "ports": [{"name": "http", "containerPort": 8080}],
        "env": env,
        "resources": resources,
        "volumeMounts": mounts,
        "securityContext": security_context,
        "readinessProbe": {
            "httpGet": {"path": "/healthz", "port": 8080},
            "initialDelaySeconds": 0,
            "periodSeconds": 1,
            "timeoutSeconds": 1,
            "successThreshold": 1,
            "failureThreshold": 5,
        },
    }
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 2,
        "automountServiceAccountToken": False,
        "containers": [container],
    }
    if volumes:
        pod_spec["volumes"] = volumes
    if spec.runtime == "python":
        pod_spec["securityContext"] = {"fsGroup": 10001}
    if image_pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": name} for name in image_pull_secrets]
    if spec.gpu > 0 and gpu_runtime_class:
        pod_spec["runtimeClassName"] = gpu_runtime_class
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": labels,
            "annotations": {"rime.io/worker-id": worker_id},
        },
        "spec": pod_spec,
    }


def _parse_timestamp(text: str) -> float:
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    iso = re.sub(r"(\.\d{6})\d+", r"\1", iso)
    return datetime.fromisoformat(iso).timestamp()


def parse_kubernetes_logs(text: str, since: float) -> list[LogEntry]:
    entries: list[LogEntry] = []
    previous: LogEntry | None = None
    for raw in text.splitlines():
        match = _LOG_PREFIX.match(raw)
        if match is not None:
            previous = LogEntry(
                ts=_parse_timestamp(match.group(1)),
                stream="stdout",
                line=match.group(2).rstrip("\r"),
            )
            entries.append(previous)
        elif previous is not None:
            line = raw.rstrip("\r")
            previous.line = previous.line + "\n" + line if previous.line else line
        else:
            entries.append(LogEntry(ts=since, stream="stdout", line=raw.rstrip("\r")))
    return [entry for entry in entries if entry.ts >= since - 0.001]


class KubernetesRuntimeInstance:
    def __init__(self, runtime: KubernetesRuntime, pod_name: str, namespace: str, base_url: str):
        self.runtime = runtime
        self.instance_id = pod_name
        self.external_id = pod_name
        self.namespace = namespace
        self.base_url = base_url

    async def stop(self) -> None:
        await self.runtime._delete_pod(self.instance_id)

    async def logs_since(self, since: float) -> list[LogEntry]:
        return await self.runtime._read_logs(self.instance_id, since)


class KubernetesRuntime:
    name = "kubernetes"

    def __init__(
        self,
        *,
        runtime_image: str,
        namespace: str = "rime",
        core_api: Any | None = None,
        image_pull_policy: str = "IfNotPresent",
        state_size: str = "1Gi",
        startup_timeout: float = 60.0,
        poll_interval: float = 0.2,
        image_pull_secrets: list[str] | None = None,
        gpu_runtime_class: str | None = None,
    ) -> None:
        self.runtime_image = runtime_image
        self.namespace = namespace
        self.image_pull_policy = image_pull_policy
        self.state_size = state_size
        self.startup_timeout = startup_timeout
        self.poll_interval = poll_interval
        self.image_pull_secrets = image_pull_secrets or []
        self.gpu_runtime_class = gpu_runtime_class
        if core_api is None:
            try:
                from kubernetes import client, config
            except ImportError as exc:
                raise RuntimeStartError(
                    "the kubernetes package is required for the Kubernetes runtime"
                ) from exc
            try:
                config.load_incluster_config()
            except Exception:
                try:
                    config.load_kube_config()
                except Exception as exc:
                    raise RuntimeStartError(
                        "could not load Kubernetes configuration: " + str(exc)
                    ) from exc
            core_api = client.CoreV1Api()
        self._api = core_api

    def _api_exception(self):
        from kubernetes.client.exceptions import ApiException

        return ApiException

    async def _ensure_configmap(self, spec: FunctionSpec) -> None:
        if not spec.code:
            raise RuntimeStartError("python functions require code")
        manifest = build_configmap_manifest(spec, self.namespace)
        try:
            await asyncio.to_thread(
                self._api.create_namespaced_config_map, self.namespace, manifest
            )
        except Exception as exc:
            api_exception = self._api_exception()
            if isinstance(exc, api_exception) and getattr(exc, "status", None) == 409:
                return
            raise RuntimeStartError(
                f"could not create code ConfigMap {configmap_name(spec)!r}: {exc}"
            ) from exc

    async def _ensure_state_pvc(self, spec: FunctionSpec) -> None:
        manifest = build_state_pvc_manifest(spec, self.namespace, self.state_size)
        try:
            await asyncio.to_thread(
                self._api.create_namespaced_persistent_volume_claim, self.namespace, manifest
            )
        except Exception as exc:
            api_exception = self._api_exception()
            if isinstance(exc, api_exception) and getattr(exc, "status", None) == 409:
                return
            raise RuntimeStartError(
                f"could not create state PVC {state_pvc_name(spec)!r}: {exc}"
            ) from exc

    async def _log_tail(self, pod_name: str, limit: int = 8) -> str:
        try:
            entries = await self._read_logs(pod_name, 0.0)
        except Exception:
            return "(no logs available)"
        lines = [f"[{entry.stream}] {entry.line}" for entry in entries[-limit:]]
        return " | ".join(lines) if lines else "(no logs available)"

    async def _wait_until_ready(self, pod_name: str) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.startup_timeout
        while True:
            try:
                pod = await asyncio.to_thread(
                    self._api.read_namespaced_pod_status, pod_name, self.namespace
                )
            except Exception as exc:
                api_exception = self._api_exception()
                if isinstance(exc, api_exception) and getattr(exc, "status", None) == 404:
                    raise RuntimeStartError(f"function pod {pod_name!r} disappeared") from exc
                raise RuntimeStartError(f"could not inspect function pod: {exc}") from exc
            status = getattr(pod, "status", None)
            phase = getattr(status, "phase", None)
            if phase in {"Failed", "Succeeded"}:
                tail = await self._log_tail(pod_name)
                raise RuntimeStartError(f"function pod ended with phase {phase}: {tail}")
            container_statuses = getattr(status, "container_statuses", None) or []
            ready = any(getattr(item, "ready", False) for item in container_statuses)
            pod_ip = getattr(status, "pod_ip", None)
            if phase == "Running" and ready and pod_ip:
                return str(pod_ip)
            remaining = deadline - loop.time()
            if remaining <= 0:
                tail = await self._log_tail(pod_name)
                raise RuntimeStartError(
                    f"function pod did not become ready within {self.startup_timeout:.1f}s: {tail}"
                )
            await asyncio.sleep(min(self.poll_interval, remaining))

    async def create_instance(
        self, spec: FunctionSpec, worker_id: str
    ) -> KubernetesRuntimeInstance:
        pod_name = f"rime-{spec.function_name}-{uuid.uuid4().hex[:8]}"
        if spec.stateful:
            await self._ensure_state_pvc(spec)
        if spec.runtime == "python":
            await self._ensure_configmap(spec)
        manifest = build_pod_manifest(
            spec,
            worker_id,
            runtime_image=self.runtime_image,
            namespace=self.namespace,
            image_pull_policy=self.image_pull_policy,
            image_pull_secrets=self.image_pull_secrets,
            gpu_runtime_class=self.gpu_runtime_class,
            pod_name=pod_name,
        )
        try:
            await asyncio.to_thread(self._api.create_namespaced_pod, self.namespace, manifest)
        except Exception as exc:
            raise RuntimeStartError(f"could not create function pod: {exc}") from exc
        try:
            pod_ip = await self._wait_until_ready(pod_name)
        except asyncio.CancelledError:
            await self._delete_pod(pod_name)
            raise
        except Exception:
            await self._delete_pod(pod_name)
            raise
        return KubernetesRuntimeInstance(self, pod_name, self.namespace, f"http://{pod_ip}:8080")

    async def _delete_pod(self, pod_name: str) -> None:
        try:
            await asyncio.to_thread(
                self._api.delete_namespaced_pod,
                pod_name,
                self.namespace,
                grace_period_seconds=0,
            )
        except Exception as exc:
            api_exception = self._api_exception()
            if isinstance(exc, api_exception) and getattr(exc, "status", None) == 404:
                return
            raise

    async def _read_logs(self, pod_name: str, since: float) -> list[LogEntry]:
        now = time.time()
        seconds = max(1, math.ceil(now - since)) if since > 0 else None
        kwargs: dict[str, Any] = {
            "name": pod_name,
            "namespace": self.namespace,
            "timestamps": True,
            "tail_lines": 5000,
            "_request_timeout": 15,
        }
        if seconds is not None:
            kwargs["since_seconds"] = seconds
        try:
            text = await asyncio.to_thread(self._api.read_namespaced_pod_log, **kwargs)
        except Exception as exc:
            api_exception = self._api_exception()
            if isinstance(exc, api_exception) and getattr(exc, "status", None) == 404:
                return []
            raise
        if text is None:
            return []
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        return parse_kubernetes_logs(str(text), since)

    async def cleanup_worker(self, worker_id: str) -> None:
        selector = (
            f"app.kubernetes.io/managed-by=rime,rime.io/worker-id={worker_label_value(worker_id)}"
        )
        try:
            pods = await asyncio.to_thread(
                self._api.list_namespaced_pod, self.namespace, label_selector=selector
            )
        except Exception as exc:
            raise RuntimeStartError(f"could not list worker pods: {exc}") from exc
        for pod in getattr(pods, "items", None) or []:
            name = getattr(getattr(pod, "metadata", None), "name", None)
            if name:
                with suppress(Exception):
                    await self._delete_pod(name)

    async def close(self) -> None:
        return


def _env_float(source: Mapping[str, str], key: str, default: float) -> float:
    raw = source.get(key)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{key} must be a number") from exc


def build_runtime_from_env(source: Mapping[str, str]) -> KubernetesRuntime:
    secrets = [
        item.strip()
        for item in source.get("RIME_K8S_IMAGE_PULL_SECRETS", "").split(",")
        if item.strip()
    ]
    return KubernetesRuntime(
        runtime_image=source.get("RIME_CODE_RUNTIME_IMAGE", "rime/runtime-python:local"),
        namespace=source.get("RIME_K8S_NAMESPACE", "rime"),
        image_pull_policy=source.get("RIME_K8S_IMAGE_PULL_POLICY", "IfNotPresent"),
        state_size=source.get("RIME_K8S_STATE_SIZE", "1Gi"),
        startup_timeout=_env_float(source, "RIME_STARTUP_TIMEOUT_SECONDS", 60.0),
        image_pull_secrets=secrets,
        gpu_runtime_class=source.get("RIME_K8S_GPU_RUNTIME_CLASS") or None,
    )
