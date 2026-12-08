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
