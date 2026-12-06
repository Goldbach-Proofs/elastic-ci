"""Adapt control-plane verification jobs onto elastic-ci's existing Lean verifier.

Reuses the canonical verification stack in this directory (`verify_proof.py`,
`proof_routing.py`, `lean_dep_cache.py`, `outside-guard.mjs`, and
`prepare_proof.allow_verified_imports`) instead of maintaining a parallel
verification engine.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("goldbach.control_plane_verify")

DEFAULT_SANDBOX_IMAGE = (
    "docker.m.daocloud.io/jenkins/jenkins@"
    "sha256:4d85f6cf5a8939647921564952d12a5a761f32a3bc520c2f4e5c3cafa7ea660f"
)
DEFAULT_GUARD_IMAGE = os.environ.get("GOLDBACH_GUARD_IMAGE", "goldbach-site-agent:site-check")
DEFAULT_DOCKER_RUNTIME = os.environ.get("GOLDBACH_CONTROL_PLANE_DOCKER_RUNTIME", "runsc")
IMPORT_MODULE_RE = re.compile(r"^[A-Z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*$")

MAX_STATEMENT_BYTES = 8192
STATEMENT_FORBIDDEN_RE = re.compile(
    r"(?:"
    r"/\-|\-/|--"
    r"|#[A-Za-z_][A-Za-z0-9_]*"
    r"|(?<!\.)\b(?:"
    r"sorry|admit|axiom|opaque|unsafe|partial|implemented_by|extern"
    r"|elab|macro|macro_rules|syntax|declare_syntax_cat|command|initialize"
    r"|set_option|open|import|namespace|section|end"
    r"|theorem|lemma|def|example|structure|inductive|class|instance"
    r"|variable|universe|attribute|noncomputable|mutual|export"
    r"|private|protected|scoped|local|deriving|run_cmd|run_meta"
    r")\b"
    r")"
)
BIDI_OR_INVISIBLE_CHARS = frozenset({
    "\u200b", "\u200c", "\u200d", "\u200e", "\u200f",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069", "\ufeff",
})
OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}", "⟨": "⟩"}
CLOSE_CHARS = frozenset(OPEN_TO_CLOSE.values())


def numeric_job_id(job_id: str) -> int:
    """Derive a deterministic positive 15-digit job ID for elastic routing/overflow."""
    text = str(job_id or "").strip()
    if text.isdecimal() and 1 <= int(text) < 10**18:
        return int(text)
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return 10**14 + (int.from_bytes(digest[:8], "big") % (9 * 10**14))


def _chmod_if_posix(path: Path, mode: int) -> None:
    if os.name == "posix":
        os.chmod(path, mode)


def _mkdir_readable(path: Path) -> None:
    """Create directory chain ensuring newly created directories are 0755 on POSIX."""
    missing: list[Path] = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    path.mkdir(parents=True, exist_ok=True)
    for created in reversed(missing):
        _chmod_if_posix(created, 0o755)


def _prepare_work_permissions(work: Path, uid: int = 1000, gid: int = 1000) -> None:
    """Ensure `work` and every file/subdir inside it is readable/writable by container UID 1000."""
    if os.name != "posix":
        return
    is_root = os.geteuid() == 0
    _chmod_if_posix(work, 0o755)
    if is_root:
        os.chown(work, uid, gid)
    for dirpath, dirnames, filenames in os.walk(work):
        dpath = Path(dirpath)
        for dname in dirnames:
            sub = dpath / dname
            _chmod_if_posix(sub, 0o755)
            if is_root:
                os.chown(sub, uid, gid)
        for fname in filenames:
            fpath = dpath / fname
            _chmod_if_posix(fpath, 0o644)
            if is_root:
                os.chown(fpath, uid, gid)


def copy_isolated_file(src: Path, dst: Path) -> None:
    """Copy src -> dst without ever mutating an existing hardlinked inode."""
    _mkdir_readable(dst.parent)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    shutil.copyfile(src, dst)
    _chmod_if_posix(dst, 0o644)


def _merge_verified_imports_isolated(base_idx_path: Path, overlay_idx_path: Path) -> set[str]:
    """Merge overlay verified-imports.json on top of baseline without mutating base inode."""
    base_data: dict[str, Any] = {}
    if base_idx_path.is_file():
        loaded = json.loads(base_idx_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            base_data = loaded

    overlay_loaded = json.loads(overlay_idx_path.read_text(encoding="utf-8"))
    if not isinstance(overlay_loaded, dict):
        raise ValueError("Overlay verified-imports.json must be a JSON object")

    merged = {**base_data, **overlay_loaded}
    if base_idx_path.exists() or base_idx_path.is_symlink():
        base_idx_path.unlink()
    base_idx_path.write_text(json.dumps(merged, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    _chmod_if_posix(base_idx_path, 0o644)
    return {str(k) for k in overlay_loaded.keys()}


def list_overlay_modules(overlay_snapshot: Path | None, *, proof_base: Path | None = None) -> set[str]:
    """Return module names in an overlay snapshot that are absent or differ from proof_base."""
    modules: set[str] = set()
    if not overlay_snapshot or not overlay_snapshot.is_dir():
        return modules
    base_lean = (proof_base.resolve() / "lean") if (proof_base and proof_base.is_dir()) else None
    overlay_lean = overlay_snapshot / "lean"
    if overlay_lean.is_dir():
        for src in overlay_lean.rglob("*.lean"):
            if not src.is_file():
                continue
            rel = src.relative_to(overlay_lean)
            if base_lean is not None:
                base_file = base_lean / rel
                if base_file.is_file() and base_file.read_bytes() == src.read_bytes():
                    continue
            modules.add(".".join(rel.with_suffix("").parts))
    overlay_idx = overlay_snapshot / "verified-imports.json"
    if overlay_idx.is_file():
        loaded = json.loads(overlay_idx.read_text(encoding="utf-8"))
        base_idx_path = (proof_base.resolve() / "verified-imports.json") if (proof_base and proof_base.is_dir()) else None
        base_idx = {}
        if base_idx_path is not None and base_idx_path.is_file():
            raw_base = json.loads(base_idx_path.read_text(encoding="utf-8"))
            if isinstance(raw_base, dict):
                base_idx = raw_base
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if base_idx.get(k) != v:
                    modules.add(str(k))
    return modules


def _resolve_work_root(work_root: Path | None) -> Path | None:
    if work_root is not None:
        resolved = Path(work_root).resolve()
        _mkdir_readable(resolved)
        return resolved
    env_dir = os.environ.get("GOLDBACH_CONTROL_PLANE_WORK_DIR", "").strip()
    if env_dir:
        resolved = Path(env_dir).resolve()
        _mkdir_readable(resolved)
        return resolved
    return None


def _build_lean_path(project: Path) -> str:
    """Compute container LEAN_PATH matching verify_proof.native_lean_path (no `lake` required)."""
    manifest = project / "lake-manifest.json"
    if manifest.is_file():
        packages = json.loads(manifest.read_bytes()).get("packages") or []
        names = [str(pkg["name"]) for pkg in packages]
        if len(set(names)) == len(names) and all(re.fullmatch(r"[A-Za-z0-9_]+", n) for n in names):
            return ":".join([
                *(f"/project/.lake/packages/{name}/.lake/build/lib/lean" for name in reversed(names)),
                "/project/.lake/build/lib/lean",
                "/toolchain/lib/lean",
            ])
    return "/project/.lake/build/lib/lean:/toolchain/lib/lean"


def stage_overlaid_base(proof_base: Path, overlay_snapshot: Path | None, staged_base: Path) -> set[str]:
    """Create a hardlinked clone of proof_base, then merge overlay files safely.

    Guarantees:
    - Uses instant `cp -al` when `staged_base.parent` is on the same filesystem as `proof_base`.
    - Falls back cleanly to `shutil.copytree` if across filesystems (avoids EXDEV crash).
    - Overwriting a file in `staged_base` never modifies the underlying `proof_base` inode.
    - `verified-imports.json` is merged (`{**base, **overlay}`), never wiping baseline modules.
    - Returns the set of module names added or updated by the incremental overlay.
    """
    resolved_base = proof_base.resolve(strict=True)
    same_device = (
        os.name == "posix"
        and resolved_base.is_dir()
        and resolved_base.stat().st_dev == staged_base.parent.resolve().stat().st_dev
    )
    if same_device:
        subprocess.run(["cp", "-al", str(resolved_base), str(staged_base)], check=True)
    else:
        if os.name == "posix":
            LOG.warning(
                "Cross-device staging detected (%s -> %s); falling back to copytree. "
                "Set GOLDBACH_CONTROL_PLANE_WORK_DIR on the same filesystem as proof_base.",
                resolved_base,
                staged_base.parent,
            )
        shutil.copytree(resolved_base, staged_base, symlinks=True)
    _chmod_if_posix(staged_base, 0o755)
    if (resolved_base / ".kernel-replay-base").is_file():
        try:
            import kernel_replay_cache

            kernel_replay_cache.inherit_proof_generation(resolved_base, staged_base)
            _chmod_if_posix(staged_base / ".kernel-replay-base", 0o644)
        except ImportError:
            pass

    overlay_modules: set[str] = set()
    if not overlay_snapshot or not overlay_snapshot.is_dir():
        return overlay_modules

    overlay_lean = overlay_snapshot / "lean"
    if overlay_lean.is_dir():
        for src in overlay_lean.rglob("*.lean"):
            if src.is_file():
                rel = src.relative_to(overlay_lean)
                copy_isolated_file(src, staged_base / "lean" / rel)
                overlay_modules.add(".".join(rel.with_suffix("").parts))

    overlay_idx = overlay_snapshot / "verified-imports.json"
    if overlay_idx.is_file():
        overlay_modules.update(_merge_verified_imports_isolated(staged_base / "verified-imports.json", overlay_idx))

    return overlay_modules


def validate_statement_syntax(stmt: str) -> str | None:
    """Static guard rejecting Lean command/comment injection or unbalanced delimiters in a statement."""
    if not isinstance(stmt, str) or not stmt.strip():
        return "statement must be non-empty"
    raw = stmt.encode("utf-8")
    if len(raw) > MAX_STATEMENT_BYTES:
        return f"statement exceeds {MAX_STATEMENT_BYTES} bytes"
    if "\x00" in stmt:
        return "statement contains NUL byte"
    for ch in stmt:
        if ch in BIDI_OR_INVISIBLE_CHARS:
            return "statement contains forbidden invisible or bidi control character"
        code = ord(ch)
        if code < 32 and ch not in ("\n", "\r", "\t"):
            return f"statement contains control character U+{code:04X}"
    if '"' in stmt:
        return "statement must not contain string literals"

    match = STATEMENT_FORBIDDEN_RE.search(stmt)
    if match:
        return f"statement contains forbidden Lean token/comment: {match.group(0)!r}"

    stack: list[str] = []
    for ch in stmt:
        if ch in OPEN_TO_CLOSE:
            stack.append(OPEN_TO_CLOSE[ch])
        elif ch in CLOSE_CHARS:
            if not stack or stack[-1] != ch:
                return f"statement has unbalanced delimiter {ch!r}"
            stack.pop()
    if stack:
        return f"statement has unclosed delimiter expecting {stack[-1]!r}"
    return None


def _has_precompiled_olean(proof_base: Path, toolchain: Path, module: str) -> bool:
    """Check whether `module` has a precompiled `.olean` in `proof_base` or `toolchain`."""
    rel = Path(*module.split(".")).with_suffix(".olean")
    lean_root = proof_base / "lean"
    if (lean_root / ".lake/build/lib/lean" / rel).is_file():
        return True
    packages_dir = lean_root / ".lake/packages"
    if packages_dir.is_dir():
        for pkg in packages_dir.iterdir():
            if (pkg / ".lake/build/lib/lean" / rel).is_file():
                return True
    if (toolchain / "lib/lean" / rel).is_file():
        return True
    return False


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
    """Type-check candidate task statements inside the same Lean sandbox image.

    Matching catalogue.yml, `check_statement` only allows importing Mathlib and
    modules that already have precompiled `.olean` artifacts in `proof_base` or
    `toolchain` (incremental source-only overlay `.lean` files cannot be
    imported without a compiled `.olean`).
    """
    t0 = time.monotonic()
    stmts = (job.get("payload") or {}).get("statements") or []
    if not stmts:
        return {"verdict": "rejected", "diagnostic": "empty statements list", "elapsed_ms": 0}
    if not proof_base.is_dir():
        return {"verdict": "error", "diagnostic": f"missing proof_base {proof_base}", "elapsed_ms": 0}

    extra_imports: list[str] = []
    for item in stmts:
        stmt_err = validate_statement_syntax(str(item.get("statement", "")))
        if stmt_err:
            return {
                "verdict": "rejected",
                "diagnostic": f"statement guard rejected {item.get('id') or 'task'}: {stmt_err}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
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

    resolved_base = proof_base.resolve(strict=True)
    lean_project = resolved_base / "lean"
    if not lean_project.is_dir():
        return {"verdict": "error", "diagnostic": f"missing lean project dir {lean_project}", "elapsed_ms": 0}

    overlay_modules = list_overlay_modules(overlay_snapshot)
    has_lake = (lean_project / ".lake").is_dir()
    for mod_name in extra_imports:
        if mod_name == "Mathlib":
            continue
        if mod_name in overlay_modules and not _has_precompiled_olean(resolved_base, toolchain, mod_name):
            return {
                "verdict": "rejected",
                "diagnostic": (
                    f"import {mod_name!r} is only present in the incremental source overlay and has no "
                    "precompiled .olean in proof_base yet; wait for proof-base publish before check_statement"
                ),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }
        if has_lake and not _has_precompiled_olean(resolved_base, toolchain, mod_name):
            return {
                "verdict": "rejected",
                "diagnostic": (
                    f"import {mod_name!r} has no precompiled .olean in proof_base or toolchain; "
                    "check_statement only supports Mathlib and precompiled base modules"
                ),
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

    image = _sandbox_image(sandbox_image)
    lean_path = _build_lean_path(lean_project)
    scope_file = resolved_base / "research" / "check-statement-scope.lean"
    scope_src = scope_file.read_text(encoding="utf-8") if scope_file.is_file() else ""

    # CheckStatement only imports precompiled .olean modules, so mount proof_base/lean directly :ro
    # without cloning proof_base (`cp -al` is unnecessary and avoids cross-device issues).
    with tempfile.TemporaryDirectory(prefix="gb-stmt-") as tmp:
        tmp_dir = Path(tmp)
        _chmod_if_posix(tmp_dir, 0o755)

        lines = [
            "import Mathlib",
            *(f"import {m}" for m in extra_imports if m != "Mathlib"),
            "set_option autoImplicit false",
            "set_option relaxedAutoImplicit false",
            "",
        ]
        if scope_src:
            # Scope `open Lean Elab Command` inside a dedicated section so it never leaks
            # into the checked statement expressions below.
            lines.extend([
                "section GoldbachStatementScope",
                scope_src,
                "end GoldbachStatementScope",
                "",
            ])
        for idx, item in enumerate(stmts):
            stmt = str(item.get("statement", "")).strip()
            lines.append(f"section GoldbachCheckedStmt{idx}")
            if scope_src:
                lines.append(f"#check_statement_scope ({stmt})")
            lines.append(f"example : Prop := ({stmt})")
            lines.append(f"end GoldbachCheckedStmt{idx}")

        check_dir = tmp_dir / "work"
        _mkdir_readable(check_dir)
        check_lean = check_dir / "CheckStatement.lean"
        check_lean.write_text("\n".join(lines) + "\n", encoding="utf-8")
        _chmod_if_posix(check_lean, 0o644)

        cmd = [
            "docker", "run", "--rm", "--pull", "never",
            "--runtime", docker_runtime,
            "--network", "none",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--cpus", "4",
            "--memory", "8g",
            "--memory-swap", "8g",
            "--pids-limit", "128",
            "--ulimit", "core=0:0",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
            "--mount", f"type=bind,source={lean_project},target=/project,readonly",
            "--mount", f"type=bind,source={toolchain.resolve()},target=/toolchain,readonly",
            "--mount", f"type=bind,source={check_dir},target=/work,readonly",
            "--env", f"LEAN_PATH={lean_path}",
            "--env", "LEAN_SYSROOT=/toolchain",
            "--env", "PATH=/toolchain/bin:/usr/bin:/bin",
            "--env", "HOME=/tmp",
            "--entrypoint", "/usr/bin/timeout",
            image,
            "--kill-after=10", str(timeout),
            "/toolchain/bin/lean",
            "--threads=4",
            "--tstack=400000",
            "-DautoImplicit=false",
            "-DrelaxedAutoImplicit=false",
            "/work/CheckStatement.lean",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 15)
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
        if proc.returncode == 124:
            return {
                "verdict": "rejected",
                "diagnostic": f"Lean statement check timed out after {timeout}s",
                "elapsed_ms": elapsed,
            }
        if proc.returncode == 137:
            return {
                "verdict": "rejected",
                "diagnostic": "Lean statement check exceeded memory or time limit",
                "elapsed_ms": elapsed,
            }
        diag = (proc.stderr or proc.stdout or "Lean statement check failed").strip()[-4000:]
        return {"verdict": "rejected", "diagnostic": diag, "elapsed_ms": elapsed}


def _uses_overlay_modules(work: Path, declared_imports: list[str], overlay_modules: set[str]) -> bool:
    if not overlay_modules:
        return False
    referenced = {str(m).strip() for m in declared_imports if str(m).strip()}
    outside_order = work / "outside-build-order.txt"
    if outside_order.is_file():
        referenced.update(
            line.strip() for line in outside_order.read_text(encoding="utf-8").splitlines() if line.strip()
        )
    else:
        return True
    return bool(referenced & overlay_modules)


def verify_job(
    job: dict[str, Any],
    files: dict[str, str],
    *,
    proof_base: Path,
    toolchain: Path,
    ownership_check: Path,
    overlay_snapshot: Path | None = None,
    work_root: Path | None = None,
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

    resolved_base = proof_base.resolve(strict=True)
    has_overlay = bool(list_overlay_modules(overlay_snapshot, proof_base=resolved_base))
    resolved_work_root = _resolve_work_root(work_root)
    with tempfile.TemporaryDirectory(prefix="gb-verify-", dir=resolved_work_root) as tmp:
        root = Path(tmp)
        _chmod_if_posix(root, 0o755)
        work = root / "work"
        _mkdir_readable(work)
        if has_overlay:
            staged_base = root / "base"
            overlay_modules = stage_overlaid_base(resolved_base, overlay_snapshot, staged_base)
        else:
            # No incremental overlay files: mount the immutable proof_base directly (zero cp -al).
            staged_base = resolved_base
            overlay_modules = set()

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
                _mkdir_readable(src_dst.parent)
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

        _prepare_work_permissions(work)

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
                    _prepare_work_permissions(work)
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

            _prepare_work_permissions(work)

            # Remote elastic workers only have the published proof_base, not incremental overlay files.
            # Bypass elastic routing when this job touches any overlay module.
            can_route_elastic = (
                use_elastic_routing
                and not is_assembly
                and not _uses_overlay_modules(work, imports, overlay_modules)
            )
            if use_elastic_routing and not is_assembly and not can_route_elastic:
                LOG.info(
                    "Bypassing elastic routing for job %s because it references incremental overlay modules",
                    job.get("job_id") or task_id,
                )

            if can_route_elastic:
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
