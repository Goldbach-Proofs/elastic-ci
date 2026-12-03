"""Measure a dedicated elastic node before it starts accepting proofs."""

import argparse
import json
import os
import re
import subprocess
from pathlib import Path

SHA256_RESULT = re.compile(r"^\+F:\d+:(?:SHA256|sha256):([0-9.]+)$", re.MULTILINE)


def cpu_times():
    values = [int(value) for value in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    return sum(values), values[7]


def benchmark():
    vcpus = len(os.sched_getaffinity(0))
    before_total, before_steal = cpu_times()
    result = subprocess.run(
        ["openssl", "speed", "-mr", "-seconds", "5", "-bytes", "65536", "-evp", "sha256", "-multi", str(vcpus)],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=12,
    )
    after_total, after_steal = cpu_times()
    rates = SHA256_RESULT.findall(result.stdout)
    if len(rates) != 1 or after_total <= before_total:
        raise ValueError("Invalid elastic CPU benchmark output")
    return {
        "vcpus": vcpus,
        "sha256_mib_per_vcpu_second": round(float(rates[0]) / (vcpus * 1024**2), 1),
        "cpu_steal_percent": round(100 * (after_steal - before_steal) / (after_total - before_total), 1),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--min-mib-per-vcpu-second", type=float)
    parser.add_argument("--max-steal-percent", type=float)
    args = parser.parse_args()
    result = benchmark()
    limits = args.min_mib_per_vcpu_second, args.max_steal_percent
    if all(limit is not None for limit in limits):
        result["admitted"] = (result["sha256_mib_per_vcpu_second"] >= limits[0]
                              and result["cpu_steal_percent"] <= limits[1])
    elif any(limit is not None for limit in limits):
        parser.error("Supply both admission limits or only measure")
    print(json.dumps(result))
    return 0 if result.get("admitted", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
