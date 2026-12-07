"""Native sandbox for a dedicated, credential-free Goldbach worker."""

import os
import subprocess
import time
import uuid
from contextlib import suppress
from pathlib import Path

ELASTIC_MEMORY_BYTES = 16 * 1024**3  # 16 GiB, aligned with main CI (--memory 16g).
ELASTIC_PRESSURE_BYTES = 13 * 1024**3
ELASTIC_SWAP_BYTES = 5 * 1024**3
CPU_TOPOLOGY = Path("/sys/devices/system/cpu")


class NativeOutOfMemory(RuntimeError):
    """systemd confirmed an OOM in the proof's cgroup."""


class NativeHostPressure(RuntimeError):
    """Available host memory is below the elastic worker's dispatch threshold."""


def host_used_bytes():
    memory = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        if name in {"MemTotal", "MemAvailable"}:
            memory[name] = int(value.split()[0]) * 1024
    return memory["MemTotal"] - memory["MemAvailable"]


def host_under_pressure():
    return host_used_bytes() >= ELASTIC_PRESSURE_BYTES


def distinct_core_cpus(allowed_cpus):
    """Select one available logical CPU from each guest-visible core."""
    cores = {}
    for cpu in sorted(allowed_cpus):
        siblings = (CPU_TOPOLOGY / f"cpu{cpu}/topology/thread_siblings_list").read_text().strip()
        cores.setdefault(siblings, cpu)
    return tuple(cores.values())


class NativeSandbox:
    def __init__(self, work, toolchain, project, proof, community, out, lean_path, cpus, deadline,
                 *, cpu_affinity=()):
        root = work / "sandbox"
        root.mkdir(mode=0o755)
        for name in ("usr", "etc", "tmp", "proc", "dev", "home", "root", "run", "sys",
                     "toolchain", "project", "input", "output"):
            (root / name).mkdir()
        for name in ("bin", "lib", "lib64", "sbin"):
            (root / name).symlink_to("usr/" + name)
        self.output = out
        self.deadline = deadline
        self.command = [
            "/usr/bin/systemd-run", "--quiet", "--pipe", "--wait",
            "-p", f"RootDirectory={root}",
            "-p", "User=lean-runner", "-p", "Group=lean-runner",
            "-p", "MountAPIVFS=yes", "-p", "NoNewPrivileges=yes",
            "-p", "ProtectSystem=strict", "-p", "ProtectHome=yes",
            "-p", "PrivateNetwork=yes", "-p", "PrivateDevices=yes",
            "-p", "ProtectKernelTunables=yes", "-p", "ProtectKernelModules=yes",
            "-p", "ProtectControlGroups=yes", "-p", "CapabilityBoundingSet=",
            "-p", "RestrictSUIDSGID=yes", "-p", "RestrictAddressFamilies=AF_UNIX",
            "-p", "TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=256M",
            "-p", f"MemoryHigh={ELASTIC_PRESSURE_BYTES}", "-p", f"MemoryMax={ELASTIC_MEMORY_BYTES}",
            "-p", f"MemorySwapMax={ELASTIC_SWAP_BYTES}", "-p", "OOMPolicy=kill",
            "-p", f"CPUQuota={cpus * 100}%", "-p", "TasksMax=128", "-p", "LimitCORE=0",
            "-p", "LimitFSIZE=536870912", "-p", "TimeoutStopSec=10", "-p", "KillMode=control-group",
            "-p", "BindReadOnlyPaths=/usr:/usr",
            "-p", f"BindReadOnlyPaths={toolchain}:/toolchain",
            "-p", f"BindReadOnlyPaths={project}:/project",
            "-p", f"BindReadOnlyPaths={proof}:/input",
            "-p", f"BindReadOnlyPaths={community}:/project/.lake/build/lib/lean/Conjectures",
            "--setenv", f"LEAN_PATH={lean_path}", "--setenv", "LEAN_SYSROOT=/toolchain",
            "--setenv", "PATH=/toolchain/bin:/usr/bin:/bin",
        ]
        if cpu_affinity:
            self.command += ["-p", "AllowedCPUs=" + ",".join(map(str, cpu_affinity))]

    def run(self, executable, arguments, seconds, *, output=False, capture=False):
        if host_under_pressure():
            raise NativeHostPressure()
        seconds = min(seconds, int(self.deadline - time.monotonic()))
        if seconds <= 0:
            return subprocess.CompletedProcess([], 124, "")
        unit = f"goldbach-elastic-{uuid.uuid4().hex}.service"
        command = [*self.command, "--unit", unit, "-p", f"RuntimeMaxSec={seconds + 12}"]
        if output:
            command += ["-p", f"BindPaths={self.output}:/output", "-p", "ReadWritePaths=/output"]
        command += ["--", "/usr/bin/timeout", "--kill-after=10", str(seconds), executable, *arguments]
        try:
            end = time.monotonic() + seconds + 25
            with subprocess.Popen(command, text=True, stdout=subprocess.PIPE if capture else None,
                                  stderr=subprocess.STDOUT if capture else None) as process:
                try:
                    while True:
                        remaining = end - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, seconds + 25)
                        try:
                            stdout, stderr = process.communicate(timeout=min(1, remaining))
                            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
                            break
                        except subprocess.TimeoutExpired:
                            if host_used_bytes() >= ELASTIC_MEMORY_BYTES:
                                raise NativeHostPressure("Host reached the 16 GiB memory ceiling")
                except BaseException:
                    self._systemctl("stop", unit)
                    process.kill()
                    process.communicate()
                    raise
        except subprocess.TimeoutExpired:
            self._systemctl("stop", unit)
            self._systemctl("reset-failed", unit)
            return subprocess.CompletedProcess(command, 124, "")
        except BaseException:
            self._systemctl("stop", unit)
            self._systemctl("reset-failed", unit)
            raise
        if result.returncode:
            outcome = self._systemctl("show", "-p", "Result", "--value", unit)
            self._systemctl("reset-failed", unit)
            if outcome == "oom-kill":
                raise NativeOutOfMemory()
            if outcome == "timeout":
                result.returncode = 124
        return result

    @staticmethod
    def _systemctl(*args):
        with suppress(OSError, subprocess.TimeoutExpired):
            result = subprocess.run(["/usr/bin/systemctl", *args], text=True, timeout=12,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            return result.stdout.strip()
