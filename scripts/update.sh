#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR"

echo "[update] Pulling latest commits..."
git pull --ff-only

echo "[update] Syncing uv environment..."
uv sync --frozen

if systemctl list-unit-files | grep -q '^goldbach-ci-master\.service'; then
  echo "[update] Checking Master config..."
  .venv/bin/goldbach-ci master check-config --config /etc/goldbach-ci-v4/master.toml
  echo "[update] Restarting Master (<1s, active workers unaffected)..."
  sudo systemctl restart goldbach-ci-master
fi

if systemctl list-units --type=service --all | grep -q 'goldbach-ci-worker@'; then
  echo "[update] Gracefully restarting Workers (active jobs finish cleanly)..."
  sudo systemctl restart 'goldbach-ci-worker@*'
fi

echo "[update] Complete."
