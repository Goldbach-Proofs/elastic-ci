#!/usr/bin/env bash
# Lockstep rollout/rollback for raising elastic_jit MAX_SOURCE (4 MiB -> 10 MiB),
# MAX_DIRECT (1 MiB -> 4 MiB), and MAX_MODULES (16 -> 32).
#
# ORDER MATTERS:
#   1. Run `--worker` on ALL 6 Hangzhou workers first (via Aliyun Cloud Assistant / root).
#   2. Run `--controller` on 114.55.113.128 second (restarts goldbach-ci-jit-ingress.service).
set -euo pipefail

MODE="${1:-}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STAMP="$(date -u +%Y%m%d-%H%M%SZ)"

usage() {
  echo "Usage: $0 [--worker <slot_dir> | --controller | --rollback-worker <slot_dir> | --rollback-controller]" >&2
  exit 2
}

case "$MODE" in
  --worker)
    SLOT="${2:-/opt/goldbach-elastic/jit}"
    CTRL="$SLOT/controller"
    test -f "$CTRL/elastic_jit.py" && test -f "$CTRL/elastic_jit_worker.py"
    cp -a "$CTRL/elastic_jit.py" "$CTRL/elastic_jit.py.bak-pre10m"
    cp -a "$CTRL/elastic_jit_worker.py" "$CTRL/elastic_jit_worker.py.bak-pre10m"
    install -m 0644 "$SCRIPT_DIR/elastic_jit.py" "$CTRL/elastic_jit.py"
    install -m 0644 "$SCRIPT_DIR/elastic_jit_worker.py" "$CTRL/elastic_jit_worker.py"
    python3 -B -c "import sys; sys.path.insert(0, '$CTRL'); import elastic_jit as j; assert j.MAX_SOURCE == 10*1024*1024 and j.MAX_MODULES == 32, (j.MAX_SOURCE, j.MAX_MODULES); print('worker ok:', j.MAX_SOURCE, j.MAX_MODULES)"
    ;;
  --controller)
    CTRL="/opt/goldbach-ci/elastic-pool-jit"
    test -f "$CTRL/elastic_jit.py"
    cp -a "$CTRL/elastic_jit.py" "$CTRL/elastic_jit.py.bak-pre10m"
    install -m 0644 "$SCRIPT_DIR/elastic_jit.py" "$CTRL/elastic_jit.py"
    python3 -B -c "import sys; sys.path.insert(0, '$CTRL'); import elastic_jit as j; assert j.MAX_SOURCE == 10*1024*1024 and j.MAX_MODULES == 32; print('controller ok:', j.MAX_SOURCE, j.MAX_MODULES)"
    systemctl restart goldbach-ci-jit-ingress.service
    systemctl is-active goldbach-ci-jit-ingress.service
    ;;
  --rollback-worker)
    SLOT="${2:-/opt/goldbach-elastic/jit}"
    CTRL="$SLOT/controller"
    mv -f "$CTRL/elastic_jit.py.bak-pre10m" "$CTRL/elastic_jit.py"
    mv -f "$CTRL/elastic_jit_worker.py.bak-pre10m" "$CTRL/elastic_jit_worker.py"
    echo "worker rolled back ($STAMP)"
    ;;
  --rollback-controller)
    CTRL="/opt/goldbach-ci/elastic-pool-jit"
    mv -f "$CTRL/elastic_jit.py.bak-pre10m" "$CTRL/elastic_jit.py"
    systemctl restart goldbach-ci-jit-ingress.service
    systemctl is-active goldbach-ci-jit-ingress.service
    echo "controller rolled back ($STAMP)"
    ;;
  *)
    usage
    ;;
esac
