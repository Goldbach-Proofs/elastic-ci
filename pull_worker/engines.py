"""Pluggable verification engines for gb-worker: production Leck/runc engine + strict Mock engine.

LeckEngine aligns 1:1 with 114.55.113.128's upstream prepare_proof.py / outside-guard.mjs /
verify_proof.py contract:
- Uses guard image `goldbach-site-agent:site-check` and `outside-guard.mjs` commands
  (`gap-of-file`, `imports`, `closure`, `bundle-closure`, `assembly-closure`).
- Writes exact work-dir files: `gaps.json`, `pr.module`, `task.kind`, `proof.lean`,
  `manifest.json`, and `source/<relpath>`.
- Never mutates hardlinked inodes in `proof_base` (always unlinks destination before copying overlay).
- Fails hard with verdict='error' if guard script or trusted proof_base is missing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_SANDBOX_IMAGE = (
    "docker.m.daocloud.io/jenkins/jenkins@"
    "sha256:4d85f6cf5a8939647921564952d12a5a761f32a3bc520c2f4e5c3cafa7ea660f"
)
DEFAULT_GUARD_IMAGE = "goldbach-site-agent:site-check"


def copy_isolated_file(src: Path, dst: Path) -> None:
    """Copy src -> dst without ever modifying an existing hardlinked inode."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    shutil.copyfile(src, dst)


def stage_overlaid_base(proof_base: Path, overlay_snapshot: Path | None, staged_base: Path) -> None:
    """Create an isolated hardlinked clone of proof_base, then unlink-and-copy overlay files.

    Guarantees that overwriting an existing path in staged_base NEVER modifies proof_base's inode.
    """
    if os.name == "posix" and proof_base.is_dir():
        subprocess.run(["cp", "-al", str(proof_base), str(staged_base)], check=True)
    else:
        shutil.copytree(proof_base, staged_base)

    if not overlay_snapshot or not overlay_snapshot.is_dir():
        return

    overlay_lean = overlay_snapshot / "lean"
    if overlay_lean.is_dir():
        for f in overlay_lean.rglob("*.lean"):
            if f.is_file():
                rel = f.relative_to(overlay_lean)
                copy_isolated_file(f, staged_base / "lean" / rel)

    overlay_idx = overlay_snapshot / "verified-imports.json"
    if overlay_idx.is_file():
        copy_isolated_file(overlay_idx, staged_base / "verified-imports.json")


class VerificationEngine:
    name = "base"

    def base_revision(self) -> str:
        return "unknown"

    def run_check_statement(self, job: dict[str, Any], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        raise NotImplementedError

    def run_verify(self, job: dict[str, Any], files: dict[str, str], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        raise NotImplementedError

    def run_assembly(self, job: dict[str, Any], files: dict[str, str], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        return self.run_verify(job, files, sync_proofs)


def _norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip())


class MockEngine(VerificationEngine):
    """Strict local verification engine for E2E & CI testing without Lean installed.

    Verifies that submitted theorems actually match the task's frozen statement (or negation
    for refute), rejecting trivial `theorem x : True := trivial` cheats on concrete tasks.
    """

    name = "mock"

    def base_revision(self) -> str:
        return "mock-4.36.0"

    def run_check_statement(self, job: dict[str, Any], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        t0 = time.monotonic()
        sync_proofs()
        stmts = (job.get("payload") or {}).get("statements") or []
        for item in stmts:
            s = str(item.get("statement", ""))
            if "INVALID_LEAN" in s or "sorry" in s or not s.strip():
                return {
                    "verdict": "rejected",
                    "diagnostic": f"mock lean check failed for {item.get('id')}: invalid statement",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
        return {
            "verdict": "accepted",
            "manifest": {"engine": "mock", "checked": len(stmts)},
            "diagnostic": "",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    def run_verify(self, job: dict[str, Any], files: dict[str, str], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        t0 = time.monotonic()
        sync_proofs()
        payload = job.get("payload") or {}
        entry = payload.get("entry_file", "")
        kind = payload.get("kind", "prove")
        expected_stmt = _norm_ws(str(payload.get("statement", "")))

        if entry not in files:
            return {
                "verdict": "rejected",
                "diagnostic": f"missing entry file {entry}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
        for path, src in files.items():
            if "REJECT_ME" in src or re.search(r"\bsorry\b", src):
                return {
                    "verdict": "rejected",
                    "diagnostic": f"{path}: proof contains sorry or REJECT_ME marker",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            if "TRIGGER_ERROR" in src:
                return {
                    "verdict": "error",
                    "diagnostic": f"{path}: simulated runner error",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }

        entry_src = files[entry]
        norm_entry = _norm_ws(entry_src)
        # Enforce statement match in MockEngine so `theorem x : True := trivial` cannot pass a concrete goal
        if expected_stmt:
            if kind == "refute":
                if f"¬ ({expected_stmt})" not in norm_entry and f"¬({expected_stmt})" not in norm_entry:
                    return {
                        "verdict": "rejected",
                        "diagnostic": f"{entry}: refutation theorem does not prove ¬ ({expected_stmt})",
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    }
            else:
                if expected_stmt not in norm_entry:
                    return {
                        "verdict": "rejected",
                        "diagnostic": f"{entry}: theorem statement does not match frozen goal ({expected_stmt})",
                        "elapsed_ms": int((time.monotonic() - t0) * 1000),
                    }

        file_digests = [
            {
                "path": p,
                "bytes": len(src.encode("utf-8")),
                "sha256": hashlib.sha256(src.encode("utf-8")).hexdigest(),
            }
            for p, src in sorted(files.items())
        ]
        manifest: dict[str, Any] = {
            "engine": "mock",
            "version": "0.3.5-mock",
            "module": payload.get("module"),
            "kind": kind,
            "files": file_digests,
        }
        result: dict[str, Any] = {
            "verdict": "accepted",
            "manifest": manifest,
            "diagnostic": "",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
        if kind == "cut":
            premises = [m.group(1).strip() for m in re.finditer(r"(?m)^--\s*premise:\s*(.+)$", entry_src)]
            if not premises:
                premises = [m.group(1).strip() for m in re.finditer(r"\(h\d+\s*:\s*([^)]+)\)", entry_src)]
            if len(premises) < 2:
                return {
                    "verdict": "rejected",
                    "diagnostic": "cut proof must expose at least 2 premises",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            result["children"] = premises
            manifest["children"] = premises
        return result


class LeckEngine(VerificationEngine):
    """Production engine wrapping 114.55.113.128's Lean 4.36.0 + outside-guard.mjs + runc + Leck v0.3.5."""

    name = "leck"

    def __init__(
        self,
        *,
        proof_base: Path,
        toolchain: Path,
        controller_dir: Path,
        ownership_check: Path,
        sandbox_image: str = DEFAULT_SANDBOX_IMAGE,
        guard_image: str = DEFAULT_GUARD_IMAGE,
        docker_runtime: str = "runc",
        statement_timeout: int = 35,
    ):
        self.proof_base = proof_base.resolve()
        self.toolchain = toolchain.resolve()
        self.controller_dir = controller_dir.resolve()
        self.ownership_check = ownership_check.resolve()
        self.sandbox_image = sandbox_image
        self.guard_image = guard_image
        self.docker_runtime = docker_runtime
        self.statement_timeout = statement_timeout

    def base_revision(self) -> str:
        rev_file = self.proof_base / "PROOF_MERGE_REVISION"
        if rev_file.is_file():
            return rev_file.read_text(encoding="utf-8").strip()[:16]
        return self.proof_base.name[:16]

    def _run_guard_cmd(self, staged_base: Path, work: Path, *guard_args: str, timeout: int = 60) -> tuple[bool, str]:
        guard_script = staged_base / ".github" / "scripts" / "outside-guard.mjs"
        if not guard_script.is_file():
            raise RuntimeError(f"missing required outside-guard.mjs in {staged_base}")
        cmd = [
            "docker", "run", "--rm", "--pull", "never",
            "--runtime", self.docker_runtime,
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--memory", "512m",
            "--mount", f"type=bind,source={staged_base},target=/base,readonly",
            "--mount", f"type=bind,source={work},target=/input",
            "--entrypoint", "node",
            self.guard_image,
            "/base/.github/scripts/outside-guard.mjs",
            *guard_args,
        ]
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        if proc.returncode == 0:
            return True, proc.stdout
        if proc.returncode == 1:
            refusal = next((ln[9:] for ln in proc.stdout.splitlines() if ln.startswith("REFUSED: ")), "")
            if refusal:
                return False, refusal.strip()[:1000]
        raise RuntimeError(f"outside-guard exited {proc.returncode}: {(proc.stdout or '').strip()[-800:]}")

    def run_check_statement(self, job: dict[str, Any], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        t0 = time.monotonic()
        overlay_snapshot = sync_proofs()
        stmts = (job.get("payload") or {}).get("statements") or []
        if not stmts:
            return {"verdict": "rejected", "diagnostic": "empty statements list", "elapsed_ms": 0}
        if not self.proof_base.is_dir():
            return {"verdict": "error", "diagnostic": f"missing proof_base {self.proof_base}", "elapsed_ms": 0}

        with tempfile.TemporaryDirectory(prefix="gb-stmt-") as tmp:
            tmp_dir = Path(tmp)
            staged_base = tmp_dir / "base"
            stage_overlaid_base(self.proof_base, overlay_snapshot, staged_base)

            scope_file = staged_base / "research" / "check-statement-scope.lean"
            scope_src = scope_file.read_text(encoding="utf-8") if scope_file.is_file() else ""

            extra_imports: list[str] = []
            for item in stmts:
                for m in item.get("imports") or []:
                    if m and m not in extra_imports:
                        extra_imports.append(m)

            lines = ["import Mathlib"] + [f"import {m}" for m in extra_imports] + [
                "set_option autoImplicit false",
                "set_option relaxedAutoImplicit false",
                scope_src,
                "",
            ]
            for idx, item in enumerate(stmts):
                stmt = str(item.get("statement", "")).strip()
                if scope_src:
                    lines.append(f"#check_statement_scope ({stmt})")
                lines.append(f"example : Prop := ({stmt})")
                lines.append(f"-- checked[{idx}]: {item.get('id')}")

            check_dir = tmp_dir / "work"
            check_dir.mkdir(mode=0o755)
            check_lean = check_dir / "CheckStatement.lean"
            check_lean.write_text("\n".join(lines) + "\n", encoding="utf-8")
            os.chmod(check_lean, 0o644)

            cmd = [
                "docker", "run", "--rm", "--pull", "never",
                "--runtime", self.docker_runtime,
                "--network", "none",
                "--read-only",
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--cpus", "4",
                "--memory", "8g",
                "--pids-limit", "128",
                "-v", f"{staged_base / 'lean'}:/project:ro",
                "-v", f"{self.toolchain}:/toolchain:ro",
                "-v", f"{check_dir}:/work:ro",
                "-w", "/project",
                "-e", "PATH=/toolchain/bin:/usr/bin:/bin",
                "-e", "HOME=/tmp",
                self.sandbox_image,
                "bash", "-lc",
                "lake env lean -j 2 --tstack=400000 -DautoImplicit=false /work/CheckStatement.lean",
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.statement_timeout)
            except subprocess.TimeoutExpired:
                return {
                    "verdict": "rejected",
                    "diagnostic": f"Lean statement check timed out after {self.statement_timeout}s",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            elapsed = int((time.monotonic() - t0) * 1000)
            if proc.returncode == 0:
                return {
                    "verdict": "accepted",
                    "manifest": {"engine": "lean-4.36.0", "checked": len(stmts), "imports": extra_imports},
                    "diagnostic": "",
                    "elapsed_ms": elapsed,
                }
            diag = (proc.stderr or proc.stdout or "Lean statement check failed").strip()[-4000:]
            return {"verdict": "rejected", "diagnostic": diag, "elapsed_ms": elapsed}

    def run_verify(self, job: dict[str, Any], files: dict[str, str], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        return self._run_upstream_verifier(job, files, sync_proofs, is_assembly=False)

    def run_assembly(self, job: dict[str, Any], files: dict[str, str], sync_proofs: Callable[[], Path]) -> dict[str, Any]:
        return self._run_upstream_verifier(job, files, sync_proofs, is_assembly=True)

    def _run_upstream_verifier(
        self,
        job: dict[str, Any],
        files: dict[str, str],
        sync_proofs: Callable[[], Path],
        *,
        is_assembly: bool,
    ) -> dict[str, Any]:
        """Stage exact upstream prepare_proof/assemble work layout and invoke verify_proof.verify()."""
        t0 = time.monotonic()
        overlay_snapshot = sync_proofs()
        payload = job.get("payload") or {}
        entry_file = payload["entry_file"]
        module = payload["module"]
        kind = "prove" if is_assembly else payload.get("kind", "prove")

        if not self.proof_base.is_dir():
            return {"verdict": "error", "diagnostic": f"missing proof_base {self.proof_base}", "elapsed_ms": 0}
        if not (self.proof_base / ".github" / "scripts" / "outside-guard.mjs").is_file():
            return {"verdict": "error", "diagnostic": "missing required outside-guard.mjs in proof_base", "elapsed_ms": 0}

        if str(self.controller_dir) not in sys.path:
            sys.path.insert(0, str(self.controller_dir))
        try:
            import prepare_proof  # type: ignore
            import verify_proof  # type: ignore
        except Exception as exc:
            return {
                "verdict": "error",
                "diagnostic": f"unable to import upstream controller from {self.controller_dir}: {exc}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        with tempfile.TemporaryDirectory(prefix="gb-verify-") as tmp:
            root = Path(tmp)
            staged_base = root / "base"
            work = root / "work"
            work.mkdir(mode=0o755)
            stage_overlaid_base(self.proof_base, overlay_snapshot, staged_base)

            # Build canonical manifest + source/ tree matching upstream prepare_proof.py
            manifest_entries: list[dict[str, Any]] = []
            for relpath in sorted(files.keys()):
                raw = files[relpath].encode("utf-8")
                manifest_entries.append({
                    "path": relpath,
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                })
                src_dst = work / "source" / relpath.removeprefix("lean/")
                src_dst.parent.mkdir(parents=True, exist_ok=True)
                src_dst.write_bytes(raw)

            entry_bytes = files[entry_file].encode("utf-8")
            (work / "pr.module").write_text(module + "\n", encoding="utf-8")
            (work / "task.kind").write_text(kind, encoding="utf-8")
            (work / "proof.lean").write_bytes(entry_bytes)
            (work / "statement.txt").write_text(payload["statement"], encoding="utf-8")
            (work / "manifest.json").write_bytes(
                json.dumps(manifest_entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            )

            gap_desc = {
                "id": payload.get("task_id") or payload.get("parent_id") or "",
                "module": module,
                "file": entry_file,
                "statement": payload["statement"],
                "imports": payload.get("imports") or [],
            }
            (work / "gaps.json").write_text(json.dumps({"gaps": [gap_desc]}, ensure_ascii=False), encoding="utf-8")
            (work / "imports.json").write_text(json.dumps(payload.get("imports") or []), encoding="utf-8")

            if os.name == "posix" and os.geteuid() == 0:
                os.chown(work, 1000, 1000)

            try:
                if is_assembly:
                    ok, msg = self._run_guard_cmd(
                        staged_base, work, "assembly-closure", "/base", "/input/imports.json", entry_file, "/input", timeout=120
                    )
                    if not ok:
                        return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                else:
                    ok, msg = self._run_guard_cmd(staged_base, work, "gap-of-file", "/input/gaps.json", entry_file, "/input")
                    if not ok:
                        return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

                    if len(manifest_entries) > 1:
                        ok, msg = self._run_guard_cmd(
                            staged_base, work, "bundle-closure", "/base", "/input/imports.json",
                            entry_file, "/input/manifest.json", "/input/source", "/input", timeout=90,
                        )
                        if not ok:
                            return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                    else:
                        prepare_proof.allow_verified_imports(staged_base, work)
                        ok, msg = self._run_guard_cmd(
                            staged_base, work, "imports", "/input/proof.lean", "/input/imports.json", "/input/build-imports.json"
                        )
                        if not ok:
                            return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                        ok, msg = self._run_guard_cmd(
                            staged_base, work, "closure", "/base", "/input/build-imports.json", entry_file, "/input", timeout=90
                        )
                        if not ok:
                            return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

                manifest = verify_proof.verify(
                    entry_file,
                    work,
                    staged_base / "lean",
                    self.toolchain,
                    self.ownership_check,
                )
            except Exception as exc:
                cls_name = type(exc).__name__
                verdict = "rejected" if ("Reject" in cls_name or "Refused" in cls_name) else "error"
                diag = getattr(exc, "private_diagnostic", None) or str(exc)
                return {
                    "verdict": verdict,
                    "diagnostic": str(diag)[-8000:],
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }

            res: dict[str, Any] = {
                "verdict": "accepted",
                "manifest": manifest if isinstance(manifest, dict) else {"raw": str(manifest)},
                "diagnostic": "",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
            if isinstance(manifest, dict) and manifest.get("children"):
                res["children"] = manifest["children"]
            return res
