"""Adapt control-plane verification jobs onto elastic-ci's existing Lean verifier.

Reuses the canonical verification stack in this directory (`verify_proof.py`,
`proof_routing.py`, `lean_dep_cache.py`, `outside-guard.mjs`, and
`prepare_proof.allow_verified_imports`) instead of maintaining a parallel
verification engine.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

DEFAULT_SANDBOX_IMAGE = (
    "docker.m.daocloud.io/jenkins/jenkins@"
    "sha256:4d85f6cf5a8939647921564952d12a5a761f32a3bc520c2f4e5c3cafa7ea660f"
)
DEFAULT_GUARD_IMAGE = os.environ.get("GOLDBACH_GUARD_IMAGE", "goldbach-site-agent:site-check")
DEFAULT_DOCKER_RUNTIME = os.environ.get("GOLDBACH_CONTROL_PLANE_DOCKER_RUNTIME", "runsc")
IMPORT_MODULE_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*$")


def numeric_job_id(job_id: str) -> int:
    """Derive a deterministic positive 15-digit job ID for elastic routing/overflow."""
    text = str(job_id or "").strip()
    if text.isdecimal() and 1 <= int(text) < 10**18:
        return int(text)
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return 10**14 + (int.from_bytes(digest[:8], "big") % (9 * 10**14))


def copy_isolated_file(src: Path, dst: Path) -> None:
    """Copy src -> dst without ever mutating an existing hardlinked inode."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    shutil.copyfile(src, dst)


def stage_overlaid_base(proof_base: Path, overlay_snapshot: Path | None, staged_base: Path) -> None:
    """Create a hardlinked clone of proof_base, then unlink-and-copy overlay files.

    Guarantees that overwriting a path in `staged_base` never modifies the
    underlying `proof_base` inode.
    """
    if os.name == "posix" and proof_base.is_dir():
        subprocess.run(["cp", "-al", str(proof_base), str(staged_base)], check=True)
    else:
        shutil.copytree(proof_base, staged_base)

    if not overlay_snapshot or not overlay_snapshot.is_dir():
        return

    overlay_lean = overlay_snapshot / "lean"
    if overlay_lean.is_dir():
        for src in overlay_lean.rglob("*.lean"):
            if src.is_file():
                rel = src.relative_to(overlay_lean)
                copy_isolated_file(src, staged_base / "lean" / rel)

    overlay_idx = overlay_snapshot / "verified-imports.json"
    if overlay_idx.is_file():
        copy_isolated_file(overlay_idx, staged_base / "verified-imports.json")


def _safe_relpath(raw: str) -> Path:
    text = str(raw or "").strip().replace("\\", "/")
    if not text or text.startswith("/") or ".." in Path(text).parts:
        raise ValueError(f"Unsafe relative path in submission payload: {raw!r}")
    return Path(text)


def _sandbox_image(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    try:
        import verify_proof

        return getattr(verify_proof, "IMAGE", DEFAULT_SANDBOX_IMAGE)
    except Exception:
        return DEFAULT_SANDBOX_IMAGE


def run_guard(
    staged_base: Path,
    work: Path,
    *guard_args: str,
    guard_image: str = DEFAULT_GUARD_IMAGE,
    docker_runtime: str = DEFAULT_DOCKER_RUNTIME,
    timeout: int = 60,
) -> tuple[bool, str]:
    """Execute upstream outside-guard.mjs inside the locked-down guard container."""
    guard_script = staged_base / ".github" / "scripts" / "outside-guard.mjs"
    if not guard_script.is_file():
        raise RuntimeError(f"Missing required outside-guard.mjs in {staged_base}")
    cmd = [
        "docker", "run", "--rm", "--pull", "never",
        "--runtime", docker_runtime,
        "--network", "none",
        "--read-only",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--memory", "512m",
        "--mount", f"type=bind,source={staged_base},target=/base,readonly",
        "--mount", f"type=bind,source={work},target=/input",
        "--entrypoint", "node",
        guard_image,
        "/base/.github/scripts/outside-guard.mjs",
        *guard_args,
    ]
    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    if proc.returncode == 0:
        return True, proc.stdout
    if proc.returncode == 1:
        refusal = next((ln[9:] for ln in proc.stdout.splitlines() if ln.startswith("REFUSED: ")), "")
        if refusal:
            return False, refusal.strip()[:1000]
    raise RuntimeError(f"outside-guard exited {proc.returncode}: {(proc.stdout or '').strip()[-800:]}")


def check_statement(
    job: dict[str, Any],
    *,
    proof_base: Path,
    toolchain: Path,
    overlay_snapshot: Path | None = None,
    sandbox_image: str | None = None,
    docker_runtime: str = DEFAULT_DOCKER_RUNTIME,
    timeout: int = 35,
) -> dict[str, Any]:
    """Type-check candidate task statements inside the same Lean sandbox image."""
    t0 = time.monotonic()
    stmts = (job.get("payload") or {}).get("statements") or []
    if not stmts:
        return {"verdict": "rejected", "diagnostic": "empty statements list", "elapsed_ms": 0}
    if not proof_base.is_dir():
        return {"verdict": "error", "diagnostic": f"missing proof_base {proof_base}", "elapsed_ms": 0}

    extra_imports: list[str] = []
    for item in stmts:
        for mod in item.get("imports") or []:
            mod_name = str(mod or "").strip()
            if not mod_name:
                continue
            if not IMPORT_MODULE_RE.fullmatch(mod_name):
                return {
                    "verdict": "rejected",
                    "diagnostic": f"invalid import module name: {mod_name!r}",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
            if mod_name not in extra_imports:
                extra_imports.append(mod_name)

    image = _sandbox_image(sandbox_image)
    with tempfile.TemporaryDirectory(prefix="gb-stmt-") as tmp:
        tmp_dir = Path(tmp)
        staged_base = tmp_dir / "base"
        stage_overlaid_base(proof_base, overlay_snapshot, staged_base)

        scope_file = staged_base / "research" / "check-statement-scope.lean"
        scope_src = scope_file.read_text(encoding="utf-8") if scope_file.is_file() else ""

        lines = [
            "import Mathlib",
            *(f"import {m}" for m in extra_imports),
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
        if os.name == "posix":
            os.chmod(check_lean, 0o644)

        cmd = [
            "docker", "run", "--rm", "--pull", "never",
            "--runtime", docker_runtime,
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--cpus", "4",
            "--memory", "8g",
            "--pids-limit", "128",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
            "-v", f"{staged_base / 'lean'}:/project:ro",
            "-v", f"{toolchain}:/toolchain:ro",
            "-v", f"{check_dir}:/work:ro",
            "-w", "/project",
            "-e", "PATH=/toolchain/bin:/usr/bin:/bin",
            "-e", "HOME=/tmp",
            image,
            "bash", "-lc",
            "lake env lean -j 2 --tstack=400000 -DautoImplicit=false /work/CheckStatement.lean",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return {
                "verdict": "rejected",
                "diagnostic": f"Lean statement check timed out after {timeout}s",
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


def verify_job(
    job: dict[str, Any],
    files: dict[str, str],
    *,
    proof_base: Path,
    toolchain: Path,
    ownership_check: Path,
    overlay_snapshot: Path | None = None,
    is_assembly: bool = False,
    use_elastic_routing: bool = False,
    guard_image: str = DEFAULT_GUARD_IMAGE,
    docker_runtime: str = DEFAULT_DOCKER_RUNTIME,
    verify_fn: Callable[..., Any] | None = None,
    guard_fn: Callable[..., tuple[bool, str]] | None = None,
    allow_verified_imports_fn: Callable[[Path, Path], None] | None = None,
) -> dict[str, Any]:
    """Prepare a control-plane proof/assembly job and run elastic-ci's verifier."""
    t0 = time.monotonic()
    payload = job.get("payload") or {}
    entry_file = str(payload.get("entry_file") or "").strip()
    module = str(payload.get("module") or "").strip()
    kind = "prove" if is_assembly else str(payload.get("kind") or "prove").strip()

    if not entry_file or entry_file not in files:
        return {
            "verdict": "rejected",
            "diagnostic": f"missing entry file {entry_file!r}",
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    if not proof_base.is_dir():
        return {"verdict": "error", "diagnostic": f"missing proof_base {proof_base}", "elapsed_ms": 0}
    if guard_fn is None and not (proof_base / ".github" / "scripts" / "outside-guard.mjs").is_file():
        return {
            "verdict": "error",
            "diagnostic": f"missing required outside-guard.mjs in {proof_base}",
            "elapsed_ms": 0,
        }

    local_verify = verify_fn
    if local_verify is None:
        try:
            import verify_proof

            local_verify = verify_proof.verify
        except Exception as exc:
            return {
                "verdict": "error",
                "diagnostic": f"unable to import verify_proof: {exc}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

    run_guard_call = guard_fn or (
        lambda base_dir, work_dir, *args, timeout=60: run_guard(
            base_dir,
            work_dir,
            *args,
            guard_image=guard_image,
            docker_runtime=docker_runtime,
            timeout=timeout,
        )
    )

    with tempfile.TemporaryDirectory(prefix="gb-verify-") as tmp:
        root = Path(tmp)
        staged_base = root / "base"
        work = root / "work"
        work.mkdir(mode=0o755)
        stage_overlaid_base(proof_base, overlay_snapshot, staged_base)

        manifest_entries: list[dict[str, Any]] = []
        try:
            _safe_relpath(entry_file)
            for relpath in sorted(files.keys()):
                safe = _safe_relpath(relpath)
                raw = files[relpath].encode("utf-8")
                manifest_entries.append({
                    "path": safe.as_posix(),
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                })
                stripped = safe.as_posix().removeprefix("lean/")
                src_dst = work / "source" / stripped
                src_dst.parent.mkdir(parents=True, exist_ok=True)
                src_dst.write_bytes(raw)
        except ValueError as exc:
            return {
                "verdict": "rejected",
                "diagnostic": str(exc),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        task_id = str(payload.get("task_id") or payload.get("parent_id") or "").strip()
        statement = str(payload.get("statement") or "")
        imports = list(payload.get("imports") or [])

        (work / "gap.id").write_text(task_id + "\n", encoding="utf-8")
        (work / "pr.module").write_text(module + "\n", encoding="utf-8")
        (work / "task.kind").write_text(kind, encoding="utf-8")
        (work / "proof.lean").write_bytes(files[entry_file].encode("utf-8"))
        (work / "statement.txt").write_text(statement, encoding="utf-8")
        (work / "manifest.json").write_bytes(
            json.dumps(manifest_entries, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        gap_desc = {
            "id": task_id,
            "module": module,
            "file": entry_file,
            "statement": statement,
            "imports": imports,
            "role": str(payload.get("role") or "lemma"),
            "challenge_only": bool(payload.get("challenge_only", False)),
        }
        (work / "gaps.json").write_text(json.dumps({"gaps": [gap_desc]}, ensure_ascii=False), encoding="utf-8")
        (work / "imports.json").write_text(json.dumps(imports), encoding="utf-8")

        if os.name == "posix" and os.geteuid() == 0:
            os.chown(work, 1000, 1000)

        try:
            if is_assembly:
                ok, msg = run_guard_call(
                    staged_base, work,
                    "assembly-closure", "/base", "/input/imports.json", entry_file, "/input",
                    timeout=120,
                )
                if not ok:
                    return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
            else:
                ok, msg = run_guard_call(
                    staged_base, work,
                    "gap-of-file", "/input/gaps.json", entry_file, "/input",
                )
                if not ok:
                    return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

                if len(manifest_entries) > 1:
                    ok, msg = run_guard_call(
                        staged_base, work,
                        "bundle-closure", "/base", "/input/imports.json",
                        entry_file, "/input/manifest.json", "/input/source", "/input",
                        timeout=90,
                    )
                    if not ok:
                        return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                else:
                    if allow_verified_imports_fn is not None:
                        allow_verified_imports_fn(staged_base, work)
                    else:
                        import prepare_proof

                        prepare_proof.allow_verified_imports(staged_base, work)
                    ok, msg = run_guard_call(
                        staged_base, work,
                        "imports", "/input/proof.lean", "/input/imports.json", "/input/build-imports.json",
                    )
                    if not ok:
                        return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}
                    ok, msg = run_guard_call(
                        staged_base, work,
                        "closure", "/base", "/input/build-imports.json", entry_file, "/input",
                        timeout=90,
                    )
                    if not ok:
                        return {"verdict": "rejected", "diagnostic": msg, "elapsed_ms": int((time.monotonic() - t0) * 1000)}

            if use_elastic_routing and not is_assembly:
                import proof_routing

                manifest = proof_routing.verify_prepared(
                    entry_file,
                    work,
                    staged_base,
                    toolchain,
                    ownership_check,
                    local_verify,
                    job_id=numeric_job_id(str(job.get("job_id") or task_id)),
                )
            else:
                manifest = local_verify(
                    entry_file,
                    work,
                    staged_base / "lean",
                    toolchain,
                    ownership_check,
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


def verify_assembly(
    job: dict[str, Any],
    files: dict[str, str],
    **kwargs: Any,
) -> dict[str, Any]:
    """Verify a cut assembly job via the canonical verifier pipeline."""
    kwargs["is_assembly"] = True
    return verify_job(job, files, **kwargs)
