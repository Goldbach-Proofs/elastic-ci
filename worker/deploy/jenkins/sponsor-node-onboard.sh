#!/usr/bin/env bash
# Standardized sponsor / expansion worker onboarding & Tier A/B CPU classifier.
# Run as root on a fresh Ubuntu 24.04 x86_64 4C/16G+ node before enrolling into 114.55.113.128.
set -euo pipefail

NODE_NAME="${1:?Usage: $0 <worker-name>}"
TIER_A_MIN_MULTI="${TIER_A_MIN_MULTI:-1000}"
TIER_B_MIN_MULTI="${TIER_B_MIN_MULTI:-400}"

echo "=== [1/4] Host specs ==="
CPUS="$(nproc)"
MEM_MB="$(awk '/MemTotal:/ {print int($2/1024)}' /proc/meminfo)"
DISK_GB="$(df -BG / | awk 'NR==2 {gsub(/G/,"",$4); print $4}')"
echo "node=$NODE_NAME cpus=$CPUS mem_mb=$MEM_MB free_disk_gb=$DISK_GB"
if [ "$CPUS" -lt 4 ] || [ "$MEM_MB" -lt 13500 ] || [ "$DISK_GB" -lt 20 ]; then
  echo "ERROR: Minimum sponsor node requirements: >=4 vCPU, >=14 GiB RAM, >=20 GiB free disk." >&2
  exit 1
fi

echo "=== [2/4] CPU benchmark (5s single & multi-core SHA256) ==="
SINGLE_MIB="$(openssl speed -mr -seconds 5 -bytes 65536 -evp sha256 2>/dev/null | awk -F: '/^\+F:/ {printf "%.1f", $4/(1024*1024)}')"
MULTI_MIB="$(openssl speed -mr -seconds 5 -bytes 65536 -evp sha256 -multi "$CPUS" 2>/dev/null | awk -F: '/^\+F:/ {printf "%.1f", $4/(1024*1024)}')"
TIER="$(python3 -c "m=float('$MULTI_MIB'); print('tier_a' if m>=float('$TIER_A_MIN_MULTI') else ('tier_b' if m>=float('$TIER_B_MIN_MULTI') else 'rejected'))")"
echo "single_mib_s=$SINGLE_MIB multi_mib_s=$MULTI_MIB tier=$TIER"
if [ "$TIER" = "rejected" ]; then
  echo "ERROR: CPU throughput below Tier B floor (${TIER_B_MIN_MULTI} MiB/s)." >&2
  exit 1
fi

echo "=== [3/4] Generate worker Ed25519 signing keypair (if absent) ==="
KEY_DIR="/etc/goldbach-elastic/pool-relay"
mkdir -p "$KEY_DIR" && chmod 0700 "$KEY_DIR"
if [ ! -f "$KEY_DIR/signing.pem" ]; then
  openssl genpkey -algorithm ED25519 -out "$KEY_DIR/signing.pem"
  chmod 0600 "$KEY_DIR/signing.pem"
  openssl pkey -in "$KEY_DIR/signing.pem" -pubout -out "$KEY_DIR/signing.pub.pem"
  chmod 0644 "$KEY_DIR/signing.pub.pem"
fi

echo "=== [4/4] Controller enrollment snippet (paste into 114.55.113.128 nodes.json) ==="
cat <<JSON
{
  "$NODE_NAME": {
    "instance": "$(hostname)",
    "tier": "$TIER",
    "expires": null,
    "cpu_admitted": true,
    "single_mib_s": $SINGLE_MIB,
    "multi_mib_s": $MULTI_MIB
  }
}
JSON
echo "Public key to copy to /etc/goldbach-ci/elastic-pool-jit/${NODE_NAME}.pub.pem:"
cat "$KEY_DIR/signing.pub.pem"
