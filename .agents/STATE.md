# STATE
## Active release — resilience hardening (2026-12-13)
- Approved implementation: SPEC.md §RH T28–T36 plus the three Codex review fixes. Full backend suite passed (581 passed, 8 skipped, 9 subtests); targeted suites passed (159); Ruff, mypy, and `git diff --check` passed. Frontend separately passed (9 files, 20 tests).
- User explicitly authorized commit, push, and production deployment. Commit `b1a9fc5` is pushed; baseline `/health` and `/health/deep` were healthy. The daemon has not been recreated.
- Python tests/mypy, Bandit, Semgrep, SBOM, and CodeQL passed for `b1a9fc5`. Follow-up `d236735` fixed the pre-existing Hadolint blockers; local Hadolint is clean. Image publishing then reached Trivy but failed because its action input received literal `${GITHUB_SHA::7}` rather than shell-expanded text.
- Added a workflow output for the short SHA and passed it to Trivy as an Actions expression. This follow-up still needs commit/push and a complete publish/smoke pass.
- The ignored host `.env` now has `DOWNLOAD_PIPELINE_MAX_TRACKS=5`; this cap is not active until daemon recreation. Keep it at 5 through the canary and do not clear it automatically.
- Release order: commit and push the Trivy reference fix; wait for image publish and smoke checks; build/recreate only `daemon` per RUNBOOK; verify health and one complete five-track canary pass.
- Never stage `.env` or other credentials. No force-push, schema/data cleanup, or changes to postgres/provider containers.
- Next: commit/push the workflow fix, verify the release workflows, then deploy and verify the daemon.
