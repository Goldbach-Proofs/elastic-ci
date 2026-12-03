#!/bin/sh
# Exercise the native sandbox with a local, trusted Lean fixture.
set -eu

test "$(id -u)" = 0
test "$#" = 1
lean=/opt/goldbach-elastic/lean/bin/lean
test -x "$lean"
exec 9>/var/lib/goldbach-elastic/admin/proof.lock
flock -n 9 || exit 75
work=$(mktemp -d /var/lib/goldbach-elastic/jobs/probe.XXXXXXXX)
trap 'unlink "$work/Fixture.lean"; rmdir "$work"' EXIT
chmod 0755 "$work"
install -m 0444 "$1" "$work/Fixture.lean"

for cpus in 8 2; do
    unit="goldbach-elastic-probe-${work##*.}-$cpus"
    status=0
    systemd-run --quiet --pipe --wait --unit="$unit" \
        -p User=lean-runner -p NoNewPrivileges=yes \
        -p ProtectSystem=strict -p ProtectHome=yes -p PrivateNetwork=yes -p PrivateDevices=yes \
        -p ProtectKernelTunables=yes -p ProtectKernelModules=yes -p ProtectControlGroups=yes \
        -p 'CapabilityBoundingSet=' -p RestrictSUIDSGID=yes \
        -p 'TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=256M' \
        -p MemoryHigh=13958643712 -p MemoryMax=15247130624 -p MemorySwapMax=5368709120 -p OOMPolicy=kill \
        -p "CPUQuota=$((cpus * 100))%" -p TasksMax=128 -p LimitCORE=0 -p LimitFSIZE=536870912 \
        -p RuntimeMaxSec=90 -p TimeoutStopSec=10 -p KillMode=control-group \
        "$lean" "--threads=$cpus" "$work/Fixture.lean" || status=$?
    if test "$status" = 0; then
        exit 0
    fi
    outcome=$(systemctl show "$unit" -p Result --value)
    systemctl reset-failed "$unit"
    if test "$outcome" != oom-kill; then
        exit "$status"
    fi
    printf 'Native Lean hit the memory limit at %s threads\n' "$cpus" >&2
done
exit 75
