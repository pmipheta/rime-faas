# Admin capabilities

Rime has one admin bearer token. There is no username/password and no separate role hierarchy: the admin token is the operator credential. This page explains exactly what signing in as admin unlocks, so visitors and interviewers can see the difference without being given the token.

## Admin sign-in unlocks

| Capability | Web dashboard | CLI / API |
|---|---|---|
| **Deploy a function** | **Deploy** section after admin sign-in: paste Python `handler.py` source or enter an OCI image reference. Each deploy creates a new immutable version. | `rime deploy NAME --code FILE`, `rime deploy NAME --image REF`, `PUT /v1/functions/{name}` |
| **Choose access** | Tick **Public invoke** to let anonymous callers invoke a version (rate-limited); leave it off for admin-only invocation. | `--public-invoke`, or `public_invoke` in the publish body |
| **Configure limits** | Deploy form advanced fields: timeout (1–86400 s), idle TTL (1–86400 s), memory (32–8192 MB), CPU (0.05–8 cores), stateful + state domain (1–64 chars). | Same fields plus GPU count, environment variables and custom concurrency through `rime deploy` / `PublishFunctionRequest` |
| **Invoke any function** | The Invoke console lists every function for an admin, including private ones. | `rime invoke NAME ...` or `POST /v1/functions/{name}/invoke` with the admin token |
| **See payloads, results, errors, logs** | Open any invocation in the ledger drawer; public visitors are restricted to invocations of public functions. | `rime logs INVOCATION_ID --follow`, `GET /v1/invocations/{id}`, `/logs`, SSE `/stream` |
| **Delete functions** | Not exposed in the dashboard. | `rime delete NAME --yes`, `DELETE /v1/functions/{name}` |
| **Manage cron schedules** | Not exposed in the dashboard; schedules run in the controller and appear through the invocations they create. | `rime schedules`, `rime schedule NAME --cron "0 0 * * *" ...`, `rime unschedule ID --yes`; full update via `PUT /v1/schedules/{id}` |
| **Read controller data when public read is off** | Admin sign-in still unlocks the control room. | `GET /v1/workers`, `/v1/overview`, `/metrics` and all ledger reads |

## What admin does **not** do

- It is not a multi-user account system: no organizations, per-user RBAC, quotas, billing or audit trail beyond the invocation ledger.
- Existing versions are immutable. "Editing" a function means deploying a new version; history and old invocations remain.
- The dashboard Deploy form covers the common options. **GPU count, environment variables, custom concurrency and deleting functions remain CLI/API operations** (documented above).
- The admin token cannot make the runtime trust untrusted code. Publishing an arbitrary image or source lets code run on a worker that holds the Docker socket / pod-create permissions; treat the token as **host-level power**.
- Admin-disabled mode (`RIME_ADMIN_DISABLED=true`) ignores admin tokens entirely. Admin-disabled deployments reject admin routes with `403 admin_disabled`, hide sign-in, show the read-only demo banner and never render the Deploy form.

## Where the admin token lives

- Local stack: `RIME_ADMIN_TOKEN` in the git-ignored `.env` (the CLI reads it automatically).
- Hosted VPS: stored as the `RIME_ADMIN_TOKEN` GitHub Actions repository secret and written to `~/rime-faas/.env` (mode 600) by the deploy workflow.
- Browser: an entered token is kept in `sessionStorage` for that tab only; it is never embedded in static files, API responses or logs.
- Never commit a real token. Rotate the GitHub secret and re-run the deploy workflow if one is exposed.

## How to show this to an interviewer

1. Open https://rime.srv1971066.hstgr.cloud/ui/ **without signing in** — point out Public read-only mode, the public functions and the missing Deploy menu.
2. Sign in yourself with the owner admin token — show **Admin mode**, the **Deploy** menu and its fields (name, Python/OCI source, public invoke, advanced timeout/idle TTL/memory/CPU/stateful).
3. Deploy a small function and invoke it from the console; open the drawer to show result and logs.
4. Optionally deploy a private function (leave Public invoke unchecked), invoke it as admin, then open an incognito window to show the locked **Admin invoke** card and restricted details.
5. Switch to the terminal for `rime schedules`, `rime schedule ...`, `rime unschedule ... --yes` and `rime delete ... --yes`.
6. Sign out to return to Public read-only mode.

For a longer presentation script and likely questions, see [the interview guide](interview-guide.md).
