# Security model

Rime is a self-hosted function runner for trusted operators and trusted (or carefully reviewed) function images. It is **not** a hostile multi-tenant sandbox like AWS Lambda. This page states the boundary plainly so the demo and admin controls can be configured without surprises.

## Credentials and access modes

There are two independent bearer tokens:

- **Admin token** (`RIME_ADMIN_TOKEN`): publish/delete functions, create/update/delete cron schedules, invoke any function, and read every invocation's payload, result, error and logs.
- **Worker token** (`RIME_WORKER_TOKEN`): internal lease, heartbeat, logs and completion endpoints only.
- Tokens must differ and are compared in constant time. They are never written to static UI files or logs. A missing or wrong token returns 401; admin-disabled mode returns 403 even for a valid admin token.

Environment switches:

- `RIME_PUBLIC_READ=true` allows anonymous metadata reads (functions, workers, overview, metrics) and lists.
- Public invocation of a function requires its current version to have `public_invoke=true`. Those invocations are rate limited per client IP (default 20/min; public VPS demo 12/min). Admin invokes are not rate limited.
- Invocation detail, logs and SSE are readable without auth only for versions with `public_invoke=true`; non-public invocation details require admin. In admin-disabled mode they return `403 details_restricted`.
- `RIME_ADMIN_DISABLED=true` removes all admin capability, including in the API and UI, regardless of supplied tokens. The dashboard shows a persistent read-only demo banner and never renders the Deploy form in this mode. The hosted VPS at `rime.srv1971066.hstgr.cloud` is admin-enabled for the project owner instead (see below); an admin-disabled configuration remains supported for public showcases. Schedule routes are rejected with `403 admin_disabled` before request validation, like the other admin routes.

The dashboard's admin sign-in validates the token through `/v1/auth`, stores it in `sessionStorage` only, and offers a Sign out button. After sign-in on an admin-enabled controller, the admin-only Deploy form calls the same `PUT /v1/functions/{name}` endpoint with that token; it is hidden while signed out or when admin is disabled, and the server still enforces authentication and validation. There is no default username/password and no browser Basic Auth prompt. The CLI reads `RIME_ADMIN_TOKEN` from the environment or the nearest project `.env` (falling back to the editable checkout's `.env`); prefer those to passing `--token` in shell history. `.env` is git-ignored; `rime up` generates strong random tokens and never prints them.

## Hosted deployment posture

- The hosted VPS at `rime.srv1971066.hstgr.cloud` is **admin-enabled for the project owner** (`RIME_ADMIN_DISABLED=false`). Anonymous visitors keep public metadata reads and can invoke the public functions; signing in with the owner's admin token reveals Deploy, private invokes, payloads/logs and schedule management. Treat that token as host-level power and keep it secret.
- Only pre-registered functions are public; anyone can invoke them and read their results/logs, so those functions must not hold secrets or perform sensitive actions.
- The hosted deployment has one seeded `0 0 * * *` UTC schedule for `site-health` (daily at 00:00 UTC / 07:00 Asia/Bangkok). Its automatic invocations bypass the public caller rate limit but appear in the same public ledger. Schedule management requires the admin token; admin-disabled deployments reject schedule routes with `403 admin_disabled`.
- The demo's `short-links` registry is intentionally stateful and public; stored mappings are visible and not confidential.
- The worker has access to the host Docker socket. The container boundary is the isolation boundary, so arbitrary admin-created functions are equivalent to code execution with worker privileges. That is why the admin token is owner-only, why the public demo remains limited to audited public functions, and why `RIME_ADMIN_DISABLED=true` remains the recommended posture for untrusted showcases.
- The VPS worker and admin tokens live only in `/home/deployer/rime-faas/.env` (mode 600) and are not in Git. The admin token is stored as the `RIME_ADMIN_TOKEN` GitHub Actions repository secret; the deploy workflow writes it to `.env` on the self-hosted runner. Rotate it by updating the secret and re-running the deploy workflow. The production Compose file sets `RIME_ADMIN_DISABLED=false` with public read enabled.

For the complete table of what the admin token can and cannot do, see [admin capabilities](admin-capabilities.md).

## Container hardening

- Code functions use the hardened runtime image (non-root UID 10001), read-only root filesystem, writable tmpfs `/tmp`, `cap_drop: ALL`, `no-new-privileges`, memory/CPU limits and a pids limit. State volumes are the only writable persistent path.
- Image functions run the author's image; memory/CPU limits and capability dropping are applied, but the image's user/filesystem expectations are respected. Only publish images you trust.
- Kubernetes code Pods add a read-only root filesystem, non-root user, dropped capabilities, no privilege escalation, no service account token and a readiness probe. Kubernetes function Pods cannot access the controller's data volume by default.
- GPU access is requested as an explicit resource; it is not available in the hosted demo.

## Network and secrets

- The controller API is bound to localhost on the VPS; Traefik terminates TLS and forwards only HTTPS. The worker and controller share an internal Compose network; function containers live on a separate `rime-sandbox` network and have no route to the controller. Egress from function containers is not blocked in v1. The seeded `site-health` function makes outbound HTTPS GET requests to three fixed `.hstgr.cloud` hosts once daily at 00:00 UTC and records status, latency and TLS expiry in the public ledger.
- Use digest-pinned images for reproducible content. Tags can move between pulls.
- Keep real tokens in an ignored `.env` or a secrets manager. Rotate after any exposure. Both demo apps referenced in earlier work share a short password; that password is not present in this repository and should not be reused for Rime admin access.
- Worker tokens should be unique per environment. VPS provisioning creates a random value; local examples use placeholders that must be replaced.

## Reporting and known gaps

No hard multi-tenant isolation, admission of untrusted code, secrets vault, billing/quota enforcement, controller HA, or egress firewall exists in v1. Cron scheduling has no alert delivery, timezone selection or catch-up after controller downtime. The worker's Docker socket and pod-create permissions are high-value targets. If you need to run untrusted code, place workers behind gVisor/Kata/Firecracker or a dedicated strong isolation boundary, add per-tenant quotas/rate limits, and do not enable admin access on a public endpoint. The project design document records these as explicit non-goals and next steps.
