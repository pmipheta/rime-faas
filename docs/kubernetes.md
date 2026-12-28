# Deploying Rime on Kubernetes

The manifests under `deploy/k8s` run the controller and worker in the `rime` namespace. The worker creates one Pod per warm function instance using its service account; the controller never talks to the Kubernetes API.

## Prerequisites

- A Kubernetes cluster and `kubectl` (tested on Docker Desktop Kubernetes v1.36)
- Images for the controller, worker and Python runtime, either built from GHCR or loaded locally
- A default StorageClass for the controller and stateful function PVCs

## 1. Build or pull images

The base manifests use:

- `ghcr.io/pmipheta/rime-faas-controller:latest`
- `ghcr.io/pmipheta/rime-faas-worker:latest`
- `ghcr.io/pmipheta/rime-runtime-python:latest`

For a local cluster, build local tags and use the local overlay:

```bash
docker build -f docker/controller.Dockerfile -t rime-faas-controller:local .
docker build -f docker/worker.Dockerfile -t rime-faas-worker:local .
docker build -f docker/runtime-python.Dockerfile -t rime-runtime-python:local .
# optional OCI image function example
docker build -t rime-example-image:local examples/image-function
```

Docker Desktop Kubernetes can use images present in the local Docker engine with `imagePullPolicy: IfNotPresent` (the manifests set this).

## 2. Create the token Secret

The base manifests expect a Secret named `rime-secrets` with two keys. Create it out of band; do not commit tokens.

```bash
kubectl create namespace rime --dry-run=client -o yaml | kubectl apply -f -
kubectl -n rime create secret generic rime-secrets \
  --from-literal=RIME_ADMIN_TOKEN='<long random admin token>' \
  --from-literal=RIME_WORKER_TOKEN='<different long random worker token>'
```

Generate values with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. The admin token enables publishing, deleting and reading non-public invocation details. Set a different one per environment.

## 3. Apply

Use the base overlay for GHCR images:

```bash
kubectl apply -k deploy/k8s/base
```

Or use the local overlay (rewrites controller/worker images and the Python runtime image to local tags):

```bash
kubectl apply -k deploy/k8s/local
```

Then watch pods and the controller:

```bash
kubectl -n rime get pods,pvc,svc
kubectl -n rime rollout status deploy/rime-controller
kubectl -n rime port-forward svc/rime-controller 8000:8000
```

Open http://127.0.0.1:8000/ui/ (or use `kubectl port-forward ... 8000:8000` while the UI is loaded through localhost). The controller seeds the demo functions on startup when `RIME_SEED_DEMO=true`. The default manifests set `RIME_ADMIN_DISABLED=false` and `RIME_PUBLIC_READ=true` for a local demo; set admin to disabled for a public deployment.

## What gets created

| Resource | Purpose |
|---|---|
| `Namespace rime` | Isolation boundary |
| `ServiceAccount/Role/RoleBinding rime-worker` | Namespace-scoped pod, pod logs/status, ConfigMap and PVC access for the worker |
| `Deployment rime-controller` + `Service rime-controller` | API, UI, Prometheus metrics; one replica and a 1 Gi controller PVC |
| `Deployment rime-worker` | In-cluster execution agent; service account token mounted |
| Pod `rime-<function>-<suffix>` | One warm function instance; readiness probe on `/healthz` |
| ConfigMap `rime-code-<version_id>-<sha10>` | Code handler for a Python function version |
| PVC `rime-state-<function>` | Optional persistent `/state` volume for stateful functions |

The worker's Role permits only namespaced Pod creation/get/list/delete, Pod status/log reads, ConfigMap creation and PVC creation. Function Pods use `automountServiceAccountToken: false`.

## Scheduling and storage notes

- The worker label includes a sanitized `rime.io/worker-id`; worker-scoped cleanup targets that label.
- The controller's SQLite database lives on the `rime-data` PVC. The deployment uses `Recreate` to avoid two writers.
- Stateful functions require a `state_domain`. The worker gets `RIME_STATE_DOMAIN` from its environment; the demo functions use `k8s`. Stateful function Pods use a ReadWriteOnce PVC named `rime-state-<function>` and run as a single instance. For multiple worker nodes, use a storage class that provides the same volume to workers with that domain or keep the relevant workers on one node.
- GPU Pods request `nvidia.com/gpu`. The cluster must have a GPU device plugin; `RIME_K8S_GPU_RUNTIME_CLASS` can optionally set a RuntimeClass for those Pods. GPU-requesting Pods are removed after each successful invocation rather than kept warm. Runtime stop or Pod-delete failures are retained and retried by the worker reaper while that worker process is alive.

## Verified in this repository

On Docker Desktop Kubernetes v1.36.1 (single node, `img` images):

- controller and worker Deployments rolled out; `rime-data` PVC Bound
- real Python function `hello` cold-started in a Pod; secrets were injected only into the controller/worker Pods, not function Pods
- second invoke reused the warm Pod (`cold_start=false`)
- stateful `counter` wrote a durable PVC; a second warm invoke returned `{"count": 2}`
- after the 20-second idle TTL, worker reaper removed all function Pods and the API reported replicas back to 0

The demo catalog has since moved to `cron-next`, `markdown`, `short-links` and `site-health`. This verification used the earlier seeded `hello` and `counter` placeholders; the current stateful `short-links` function uses the same Pod/PVC path.

The worker Deployment restarted once during the first rollout because the controller wasn't ready yet; it recovered on the next attempt. Add an init wait or startup probe in environments where that matters.

## Cleanup

```bash
kubectl delete -k deploy/k8s/local   # or base
kubectl delete namespace rime
```

The namespace deletion removes the controller/state PVCs and any ConfigMaps created for function versions.
