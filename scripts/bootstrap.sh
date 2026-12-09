#!/usr/bin/env bash
set -euo pipefail

ROLE="${1:-all}"
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"

if ! command -v uv >/dev/null 2>&1; then
  echo "[bootstrap] Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "[bootstrap] Syncing Python dependencies via uv..."
uv sync --frozen

echo "[bootstrap] Preparing runtime directories..."
sudo mkdir -p /etc/goldbach-ci-v4/workers /var/lib/goldbach-ci-v4/{logs,storage,work,cache,base,goal-env}
sudo chmod 0750 /etc/goldbach-ci-v4 /etc/goldbach-ci-v4/workers
sudo chmod 0755 /var/lib/goldbach-ci-v4/goal-env

if [[ "$ROLE" == "worker" || "$ROLE" == "all" ]]; then
  if ! id -u goldbach-sandbox >/dev/null 2>&1; then
    echo "[bootstrap] Creating unprivileged sandbox user: goldbach-sandbox"
    sudo useradd --system --no-create-home --shell /usr/sbin/nologin goldbach-sandbox || true
  fi
  sudo mkdir -p /var/lib/goldbach-ci-v4/cache/leck/{records,objects}
  sudo chown -R goldbach-sandbox:goldbach-sandbox /var/lib/goldbach-ci-v4/cache/leck
  sudo chmod 0777 /var/lib/goldbach-ci-v4/cache/leck /var/lib/goldbach-ci-v4/cache/leck/records /var/lib/goldbach-ci-v4/cache/leck/objects
  echo "[bootstrap] Checking Lean & Leck..."
  command -v lean && lean --version || echo "[WARN] lean 4.36.0 not found in PATH"
  command -v leck && leck --version || echo "[WARN] leck not found in PATH"
fi

echo "[bootstrap] Done. Next:"
echo "  1) Copy deploy/master.*.toml.example & master.env.example to /etc/goldbach-ci-v4/"
echo "  2) Run: .venv/bin/goldbach-ci master check-config --config /etc/goldbach-ci-v4/master.toml"
echo "  3) Install deploy/systemd/*.service and systemctl enable --now"
