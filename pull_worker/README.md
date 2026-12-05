# Pull-Mode Control-Plane Worker (`pull_worker`)

Pull-mode verification daemon that connects outbound over HTTPS to `Goldbach-Proofs/goldbach-web`'s control-plane endpoints (`/api/v1/worker/*`), eliminating inbound webhook/HMAC/reverse-tunnel coupling.

## Protocol
- `POST /api/v1/worker/heartbeat` — advertise worker slots, capabilities, host resources, and base revision
- `POST /api/v1/worker/lease` — claim a single queued `check_statement`, `verify`, or `assembly` job
- `GET /api/v1/worker/jobs/{id}/payload` (`X-Goldbach-Lease`) — fetch submitted Lean bundle
- `GET /api/v1/worker/proofs/sync` & `/file` — incrementally sync SHA-256-verified community proofs into immutable `snapshots/<sha16>` overlays
- `POST /api/v1/worker/jobs/{id}/renew` — renew active lease while Lean / Leck runs
- `POST /api/v1/worker/jobs/{id}/result` — submit `accepted` / `rejected` / `error` verdict + manifest

## Verification Engine (`LeckEngine`)
- Aligns 1:1 with `/opt/goldbach-ci/controller/{prepare_proof.py,verify_proof.py}` and `.github/scripts/outside-guard.mjs` (`goldbach-site-agent:site-check`).
- Stages `proof_base` via hardlink clone (`cp -al`) and unlinks destination paths before copying overlay files (`copy_isolated_file`) so base inodes are never mutated.
- Fails closed (`verdict="error"`) if `outside-guard.mjs` or the trusted proof base is missing.

## Deployment (Main CI or Hangzhou Worker Nodes)
1. Deploy this repository to `/opt/goldbach-elastic-ci`.
2. Copy `pull_worker/worker.env.example` to `/etc/goldbach-v3/worker.env` (`chmod 0600`) and fill `GB_WORKER_TOKEN` (scoped `["worker"]`).
3. Install `pull_worker/systemd/gb-worker.service` to `/etc/systemd/system/gb-worker.service`, then run:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now gb-worker.service
   ```
4. Verify `workers_online >= 1` on `https://www.goldbach.tech/health` (or `https://staging.goldbach.tech/health`).
