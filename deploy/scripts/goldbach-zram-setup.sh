#!/usr/bin/env bash
set -euo pipefail

# Idempotent setup for a 128 GiB zstd ZRAM swap device (priority 100 > disk swap)
if swapon --show=NAME --noheadings | grep -qE '^/dev/zram'; then
  exit 0
fi

modprobe zram
udevadm settle || true
DEV=$(zramctl --find --algorithm zstd --size 128G)
mkswap -L goldbach-zram "$DEV" >/dev/null
swapon -p 100 "$DEV"
