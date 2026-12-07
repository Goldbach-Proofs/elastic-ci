# Goldbach elastic verification sources

Each directory contains the tracked additions and modifications relative to the upstream Goldbach revision listed below. Paths inside each directory mirror the original repository. To reconstruct a source tree, check out the corresponding upstream revision in a separate checkout and copy that directory over its root, preserving file modes.

## formal

Upstream baseline: [d32e2e18154a](https://github.com/CGandGameEngineLearner/goldbach-proofs/commit/d32e2e18154abcd2ae2fa69e52d9fcfd05cf2fd6).
Original local source commit: `8cbf3d08b5a0152deb4fd9bdd628919276010f47`.

## worker

Upstream baseline: [283c9e5ca7d9](https://github.com/CGandGameEngineLearner/goldbach-proofs/commit/283c9e5ca7d98c94e61df46e3c8a53bd167f82c1).
Original local source commit: `ccec89abd3bb8c8e1d56b6d875c33e28f2eb2ebb`.

## Task-scoped verification on Hangzhou workers

The isolated Jenkins job connects to the JIT Unix socket. If that listener is unavailable, the job connects to the original runner. Each worker holds a single execution lease. CPU admission, a recent heartbeat and a matching immutable runtime are required for routing.

The controller signs no verdict on behalf of a worker. It checks the worker's enrolled key, the frozen statement and the hashes of the guarded import closure, then independently replays the certificate. Changes elsewhere on main can pass. An incompatible dependency or a failed replay sends the proof through canonical source verification. The policy file controls the source size limit, key allowlist and asynchronous audit rate.

The dedicated units under `formal/deploy/jenkins/systemd` use the production runner environment and a separate state directory. Copy the JIT Python sources into the paths named by the units. Install `elastic_jit_monitor.py` as `monitor.py`, `elastic_pool_kernel.py` as `kernel.py`, and `elastic_pool_cache_plan.py` as `cache-plan.py`. Worker sync, the internal OSS signer and the public status publisher run under separate restricted commands. Provision keys and policies on their respective hosts. Only enable the Jenkins route after the worker roster, the independent replay and the canonical fallback pass acceptance.

## Control-plane pull ingress (`/api/v1/worker/*`)

`formal/deploy/jenkins/control_plane_ingress.py` (with `formal/deploy/jenkins/systemd/goldbach-ci-control-plane-ingress.service`) pulls `check_statement`, `verify`, and `assembly` jobs from the web control plane over HTTPS without Jenkins webhooks or SSH tunnels. It syncs accepted proofs into SHA-256-verified immutable overlay snapshots and delegates Lean verification directly to `worker/deploy/jenkins/control_plane_verify.py`, reusing `outside-guard.mjs`, `verify_proof.py`, `lean_dep_cache.py`, and optional `proof_routing.verify_prepared` routing.

V3 and Jenkins share the private failure archive at `/var/lib/goldbach-ci-failures` (override with `GOLDBACH_FAILURE_ARCHIVE`). V3 writes `YYYY-MM-DD/HH/v3-<job_id>/failure.json` and, when available, the entry file as `source.lean`. New directories use `0700` and new evidence files use `0600`. An existing root must be private and owned by the service. V3 tightens old service-owned `0755` date, hour and job directories when it reuses them.

`formal/deploy/jenkins/control_plane_merge_train.py` (with `goldbach-ci-control-plane-train.{service,timer}`) runs an automated merge train every 2 minutes: it pulls unarchived accepted proofs from `/api/v1/worker/archive/pending`, builds per-proof commits via `ProofGit`, opens and auto-merges a batch PR into `goldbach-proofs` `main`, refreshes `/opt/goldbach-ci/proof-bases/current`, and acknowledges the archived commit SHA back to `/api/v1/worker/archive/ack`.

[新增弹性节点接入说明](docs/node-enrollment.md) · [部署变量示例](example.env)
