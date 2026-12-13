# Diagnosis: Post-build smoke daemon never starts

Date: 2026-12-13 | Repo: hongyime/musicstream | Status: CONFIRMED

## Symptom Contract

- Expected: the candidate daemon starts and serves `/health` during the post-build smoke job.
- Observed: the smoke job's 60-second readiness loop gets connection refused; its cleanup removes the daemon.
- Scope: CI smoke job only; production remains on the previous healthy image.
- Onset: after the media readiness fixture was added and made writable.
- Repro: run the published candidate image using the workflow's current `docker run --network host` configuration.

## Evidence

1. The image entrypoint waits for PostgreSQL at `${POSTGRES_HOST:-postgres}` and the PO-token provider at `${YTDLP_POT_PROVIDER_URL:-http://yt-pot-provider:4416}/ping` before executing uvicorn (`docker-entrypoint.sh:26-40,52-54`).
2. The workflow launches the daemon with host networking, but sets neither `POSTGRES_HOST` nor `YTDLP_POT_PROVIDER_URL`, and starts no provider service (`.github/workflows/docker-publish.yml:124-155`). Its 60-second readiness loop is shorter than the entrypoint's 90-second dependency timeout (`docker-entrypoint.sh:26`, `.github/workflows/docker-publish.yml:156-162`).
3. The captured CI output contains repeated connection-refused responses during the readiness loop, but no daemon log output before cleanup (`/tmp/musicstream-smoke-log.txt:292-307`).
4. PostgreSQL's repeated `FATAL: role "root" does not exist` messages are from the service health probe: the workflow configures bare `pg_isready`, which uses the runner's default OS username (`.github/workflows/docker-publish.yml:129-133`, `/tmp/musicstream-smoke-log.txt:358-373`). They do not identify the daemon's DB user.
5. After dependency waits are satisfied, the smoke's bare `postgresql://` URL would hit the documented driver mismatch: this image installs `psycopg2-binary`, while the runbook requires `postgresql+psycopg2://` (`requirements.txt:6`, `RUNBOOK.md:448-450`). The migration smoke workflow already uses the explicit driver (`.github/workflows/migration-smoke.yml:36,42`).
6. Follow-up run 49068715940 on commit `7963fee` passed image build, dependency checks, vulnerability scan, and daemon readiness, confirming the startup fix. The next run's labeled output showed health, OpenAPI, frontend, and stats checks passed; deep health returned HTTP 401 because it was called without auth, and the WebSocket smoke exited unsuccessfully.
7. `src/daemon.py:1044` protects deep health with `require_auth`; `src/daemon.py:1670-1674` rejects WebSockets without a valid token. `tests/test_websocket_smoke.py:48-52` specifies the required `musicstream.v1` and `bearer.<base64url-token>` subprotocols. The smoke fixture now sends these credentials, removing the false negative.

## Root Cause

The smoke fixture's host-networked container cannot use the `postgres` and `yt-pot-provider` service DNS names that the entrypoint defaults to. Neither dependency hostname is overridden, and no provider service is started; therefore the entrypoint blocks before uvicorn starts, longer than the workflow waits. The root-role PostgreSQL messages are a separate, noisy health-check misconfiguration. The smoke also uses a database URL with the wrong SQLAlchemy driver and would fail once startup reaches database initialization.

## Fix Options

| Option | Changes | Risk | Recommendation |
|---|---|---|---|
| Match the fixture to runtime dependencies | Start the pinned PO-token provider service; set the host-networked daemon's PostgreSQL/provider URLs and explicit psycopg2 driver; give the PostgreSQL health check an explicit user/database | Low; exercises the production entrypoint and DB driver | Recommended |
| Skip dependency waits in the image | Add test-only entrypoint bypass behavior | Higher; weakens the smoke's coverage of production startup | Reject |

## Verification Plan

Run the Docker publish workflow through image publish, vulnerability scan, and post-build smoke. Require `/health`, OpenAPI, API, and WebSocket checks to pass before deploying the exact published image.

## Recurrence Guard

Keep the smoke fixture aligned with `docker-entrypoint.sh`'s required dependencies and use the explicit database driver already mandated by the runbook.

## Resolution

The workflow now supplies both runtime dependencies on the host network, uses the psycopg2 URL, checks PostgreSQL with the correct role, and sends the bearer auth formats required by the HTTP and WebSocket endpoints. CI run 49069165435 passed image build, Trivy, and all smoke checks. Production deployed that tested image digest; the capped startup canary completed with 5 downloads and 0 failures, then the host cap was set to 0 and only the daemon was recreated again. Final authenticated deep health was `ok`, with scheduler running, active non-stale downloads, recent successes, and no health reasons.
