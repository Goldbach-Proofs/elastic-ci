#!/bin/sh
# Run as root on a dedicated Ubuntu elastic worker.
set -eu

test "$(id -u)" = 0
test "$(stat -fc %T /sys/fs/cgroup)" = cgroup2fs
awk '/^MemTotal:/ { found=1; if ($2 < 15360000) exit 1 } END { if (!found) exit 1 }' /proc/meminfo
command -v zramctl >/dev/null
modprobe zram

if ! getent passwd lean-runner >/dev/null; then
    useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin lean-runner
fi
test "$(id -u lean-runner)" != 0
install -d -m 0755 /opt/goldbach-elastic /var/lib/goldbach-elastic/jobs
install -d -m 0700 /var/lib/goldbach-elastic/admin

cat >/usr/local/sbin/goldbach-elastic-zram <<'SH'
#!/bin/sh
set -eu
state=/run/goldbach-elastic-zram.device
if test -s "$state"; then
    dev=$(cat "$state")
    swapon --noheadings --show=NAME | grep -Fxq "$dev" && exit 0
    exit 1
fi
modprobe zram
dev=$(zramctl --find --algorithm lz4 --size 5G)
mkswap "$dev" >/dev/null
swapon --priority 100 "$dev"
printf '%s\n' "$dev" >"$state"
SH
chmod 0755 /usr/local/sbin/goldbach-elastic-zram
cat >/etc/systemd/system/goldbach-elastic-zram.service <<'UNIT'
[Unit]
Description=Goldbach elastic worker compressed swap

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/goldbach-elastic-zram
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
UNIT

if systemctl cat apport.service >/dev/null 2>&1; then
    systemctl disable --now apport.service
    systemctl mask apport.service
fi
cat >/etc/sysctl.d/99-goldbach-worker-core.conf <<'SYSCTL'
fs.suid_dumpable=0
kernel.core_pattern=|/bin/false
SYSCTL
sysctl -q -p /etc/sysctl.d/99-goldbach-worker-core.conf
cat >/etc/security/limits.d/99-goldbach-worker-core.conf <<'LIMITS'
* hard core 0
* soft core 0
root hard core 0
root soft core 0
LIMITS
systemctl daemon-reload
systemctl enable --now goldbach-elastic-zram.service
swapon --show=NAME,TYPE,SIZE,PRIO
systemctl is-active goldbach-elastic-zram.service
