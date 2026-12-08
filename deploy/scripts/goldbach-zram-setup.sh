#!/usr/bin/env bash
set -euo pipefail

# Idempotent setup for a 512 GiB zstd ZRAM swap device (mem_limit=128G, priority 100 > disk swap)
if swapon --show=NAME --noheadings | grep -qE '^/dev/zram'; then
  exit 0
fi

modprobe zram
udevadm settle || true
DEV=$(zramctl --find --algorithm zstd --size 512G)
DEV_NAME=$(basename "$DEV")
echo 128G > "/sys/block/${DEV_NAME}/mem_limit"
mkswap -L goldbach-zram "$DEV" >/dev/null
swapon -p 100 "$DEV"
