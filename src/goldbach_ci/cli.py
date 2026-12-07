"""Unified CLI entrypoint: `goldbach-ci master ...` and `goldbach-ci worker ...`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

import uvicorn

from . import __version__
from .master.app import create_app
from .master.jwt_auth import issue_worker_jwt
from .master.preflight import format_preflight_report, run_master_preflight
from .shared.config import MasterConfig, WorkerConfig
from .shared.protocol import TrustLevel
from .worker.agent import WorkerAgent
from .worker.preflight import format_worker_preflight, run_worker_preflight


def _setup_logging(verbose: bool = False) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    )


def _resolve_config_path(explicit: str | None, default_name: str) -> Path | None:
    if explicit:
        p = Path(explicit)
        if not p.is_file():
            raise SystemExit(f"Config file not found: {p}")
        return p
    for candidate in (Path(default_name), Path("/etc/goldbach-ci-v4") / default_name):
        if candidate.is_file():
            return candidate
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="goldbach-ci", description="Goldbach CI v4 Master & Worker CLI")
    parser.add_argument("-V", "--version", action="version", version=f"goldbach-ci {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="role", required=True)

    # ── master subcommands ────────────────────────────────────────────
    master_p = sub.add_parser("master", help="CI Master commands")
    master_sub = master_p.add_subparsers(dest="action", required=True)

    m_run = master_sub.add_parser("run", help="Start CI Master HTTP server")
    m_run.add_argument("--config", help="Path to master.toml")
    m_run.add_argument("--host", help="Override bind host")
    m_run.add_argument("--port", type=int, help="Override bind port")
    m_run.add_argument("--dev", action="store_true", help="Skip remote GitHub/OSS probes at startup")

    m_chk = master_sub.add_parser("check-config", help="Run fail-fast startup preflight check")
    m_chk.add_argument("--config", help="Path to master.toml")
    m_chk.add_argument("--dev", "--no-remote", dest="dev", action="store_true", help="Skip remote GitHub/OSS probes")

    m_tok = master_sub.add_parser("issue-token", help="Issue a stateless worker JWT")
    m_tok.add_argument("--config", help="Path to master.toml")
    m_tok.add_argument("--worker-id", required=True, help="Worker ID, e.g. std-1")
    m_tok.add_argument("--tier", default="standard", help="Logical tier name (default: standard)")
    m_tok.add_argument("--trust", choices=("trusted", "untrusted"), default="trusted")
    m_tok.add_argument("--days", type=int, default=180)

    m_imp = master_sub.add_parser(
        "import-legacy-cache",
        help="Import legacy OSS/local .olean cache (mirror.sqlite and/or /var/cache/goldbach-lean-deps) into CI v4",
    )
    m_imp.add_argument("--config", help="Path to master.toml")
    m_imp.add_argument(
        "--mirror-db",
        help="Read-only path to legacy mirror.sqlite (e.g. /var/lib/goldbach-ci-cache-mirror/mirror.sqlite)",
    )
    m_imp.add_argument(
        "--local-legacy-dir",
        help="Read-only path to legacy local .olean dir (e.g. /var/cache/goldbach-lean-deps)",
    )
    m_imp.add_argument(
        "--target-local-cache",
        help="Target CI v4 worker cache dir to hardlink/copy matched .oleans into (e.g. /var/lib/goldbach-ci-v4/cache)",
    )
    m_imp.add_argument(
        "--copy-local",
        action="store_true",
        help="Copy files instead of hardlinking when populating --target-local-cache",
    )
    m_imp.add_argument("--base-dir", required=True, help="Path to base proof dir containing lean/")
    m_imp.add_argument(
        "--sources-dir",
        help="Optional directory containing lean/Conjectures/*.lean (defaults to <base-dir>/lean or proof-repo.git)",
    )
    m_imp.add_argument("--dry-run", action="store_true", help="Compute hit rate without modifying DB, OSS, or disk")
    m_imp.add_argument(
        "--oss-copy",
        action="store_true",
        help="Also server-side CopyObject matched .oleans into CI v4 repo-path OSS keys",
    )

    # ── worker subcommands ────────────────────────────────────────────
    worker_p = sub.add_parser("worker", help="CI Worker commands")
    worker_sub = worker_p.add_subparsers(dest="action", required=True)

    w_run = worker_sub.add_parser("run", help="Start CI Worker agent")
    w_run.add_argument("--config", help="Path to worker.toml")
    w_run.add_argument("--skip-preflight", action="store_true")

    w_chk = worker_sub.add_parser("check", help="Run Worker startup preflight check")
    w_chk.add_argument("--config", help="Path to worker.toml")

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)

    if args.role == "master":
        cfg_path = _resolve_config_path(getattr(args, "config", None), "master.toml")
        cfg = MasterConfig.load(cfg_path)
        jwt_auto, admin_auto = cfg.ensure_runtime_secrets()
        if jwt_auto:
            print(f"[INFO] Auto-generated persistent Worker JWT secret at {Path(cfg.db_path).parent / '.jwt_secret'}")
        if admin_auto:
            print(f"[INFO] Auto-generated Admin password at {Path(cfg.db_path).parent / '.admin_token'}")

        if args.action == "check-config":
            items = asyncio.run(run_master_preflight(cfg, verify_remotes=not args.dev))
            ok, report = format_preflight_report(items)
            print(report)
            return 0 if ok else 1

        if args.action == "issue-token":
            if len(cfg.jwt_secret) < 32:
                print("ERROR: CI_JWT_SECRET must be set in environment (>= 32 chars)", file=sys.stderr)
                return 1
            if args.tier not in cfg.tiers:
                print(f"ERROR: unknown tier {args.tier!r}; configured tiers: {sorted(cfg.tiers)}", file=sys.stderr)
                return 1
            res = issue_worker_jwt(
                secret=cfg.jwt_secret,
                worker_id=args.worker_id,
                tier=args.tier,
                trust=TrustLevel(args.trust),
                days=args.days,
                master_url=cfg.public_url,
            )
            print(res.env_snippet, end="")
            return 0

        if args.action == "import-legacy-cache":
            from .master.db import MasterStore
            from .master.git_repo import ProofRepoManager
            from .master.legacy_cache import import_legacy_mirror_cache
            from .master.storage import build_storage
            from .shared.policy import module_from_relpath

            if not args.mirror_db and not args.local_legacy_dir:
                print("ERROR: specify at least one of --mirror-db or --local-legacy-dir", file=sys.stderr)
                return 1

            base_lean = Path(args.base_dir) / "lean"
            sources: dict[str, bytes] = {}
            if args.sources_dir:
                src_root_lean = Path(args.sources_dir)
                if (src_root_lean / "lean" / "Conjectures").is_dir():
                    src_root_lean = src_root_lean / "lean"
                conjectures_dir = src_root_lean / "Conjectures"
                if conjectures_dir.is_dir():
                    for p in sorted(conjectures_dir.rglob("*.lean")):
                        rel = "lean/" + p.relative_to(src_root_lean).as_posix()
                        sources[module_from_relpath(rel)] = p.read_bytes()
            elif cfg.github_sync.enabled and Path(cfg.github_sync.local_git_dir, "HEAD").is_file():
                # Prefer live synced proof-repo.git (contains newest merged modules)
                repo = ProofRepoManager(cfg.github_sync)
                repo.sync_main_graph()
                for mod in repo.snapshot.community_graph:
                    item = repo.read_module_source(mod)
                    if item is not None:
                        sources[mod] = item[1]
            else:
                conjectures_dir = base_lean / "Conjectures"
                if conjectures_dir.is_dir():
                    for p in sorted(conjectures_dir.rglob("*.lean")):
                        rel = "lean/" + p.relative_to(base_lean).as_posix()
                        sources[module_from_relpath(rel)] = p.read_bytes()

            store = MasterStore(Path(cfg.db_path), Path(cfg.logs_dir))
            storage = build_storage(cfg) if cfg.storage.backend == "oss" else None
            try:
                snap_id = store.get_kv("target_base_snapshot_id") or ""
                st = asyncio.run(
                    import_legacy_mirror_cache(
                        store=store,
                        storage=storage,
                        mirror_db=Path(args.mirror_db) if args.mirror_db else None,
                        lean_root=base_lean,
                        community_sources=sources,
                        base_snapshot_id=snap_id,
                        dry_run=args.dry_run,
                        oss_copy=args.oss_copy,
                        local_legacy_dir=Path(args.local_legacy_dir) if args.local_legacy_dir else None,
                        target_local_cache=Path(args.target_local_cache) if args.target_local_cache else None,
                        copy_local=args.copy_local,
                    )
                )
            finally:
                store.close()
            print(
                f"Legacy cache import ({'dry-run' if args.dry_run else 'applied'}): "
                f"oss_matched={st.matched}/{st.total_modules} registered={st.registered} "
                f"skipped_existing={st.skipped_existing} copied_on_oss={st.copied_on_oss} "
                f"oss_size={st.total_bytes / 1024 / 1024:.1f} MiB | "
                f"local_matched={st.local_matched}/{st.total_modules} local_linked={st.local_linked} "
                f"local_skipped={st.local_skipped_existing} "
                f"local_size={st.local_total_bytes / 1024 / 1024:.1f} MiB"
            )
            return 0

        if args.action == "run":
            if args.host:
                cfg.host = args.host
            if args.port:
                cfg.port = args.port
            items = asyncio.run(run_master_preflight(cfg, verify_remotes=not args.dev))
            ok, report = format_preflight_report(items)
            print(report)
            if not ok:
                return 1
            app = create_app(cfg)
            uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")
            return 0

    if args.role == "worker":
        cfg_path = _resolve_config_path(getattr(args, "config", None), "worker.toml")
        cfg = WorkerConfig.load(cfg_path)
        if args.action == "check":
            items = asyncio.run(run_worker_preflight(cfg, check_master=True))
            ok, report = format_worker_preflight(items)
            print(report)
            return 0 if ok else 1

        if args.action == "run":
            if not args.skip_preflight:
                items = asyncio.run(run_worker_preflight(cfg, check_master=False))
                ok, report = format_worker_preflight(items)
                print(report)
                if not ok:
                    return 1
            agent = WorkerAgent(cfg)
            asyncio.run(agent.run_forever())
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
