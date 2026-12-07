"""Master fail-fast startup preflight check (static config + remote permission probes)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..shared.config import MasterConfig
from .git_repo import GitHubAppAuth
from .storage import build_storage


@dataclass
class CheckItem:
    name: str
    ok: bool
    detail: str
    fatal: bool = True


async def run_master_preflight(cfg: MasterConfig, *, verify_remotes: bool = True) -> list[CheckItem]:
    items: list[CheckItem] = []

    # 1. Core required tokens & minimum strength
    if len(cfg.jwt_secret) >= 32:
        items.append(CheckItem("CI_JWT_SECRET", True, f"ready ({len(cfg.jwt_secret)} chars)"))
    else:
        items.append(CheckItem("CI_JWT_SECRET", False, "missing or shorter than 32 chars"))

    if len(cfg.admin_token) >= 8:
        items.append(CheckItem("CI_ADMIN_TOKEN", True, f"ready ({len(cfg.admin_token)} chars)"))
    else:
        items.append(CheckItem("CI_ADMIN_TOKEN", False, "missing or shorter than 8 chars"))

    if len(cfg.web_ingest_token) >= 16 and len(cfg.web_callback_secret) >= 16:
        mode = "unified CI_WEB_TOKEN" if cfg.web_ingest_token == cfg.web_callback_secret else "split ingest/callback"
        items.append(CheckItem("CI_WEB_TOKEN", True, f"ready ({mode}, {len(cfg.web_ingest_token)} chars)"))
    else:
        items.append(CheckItem("CI_WEB_TOKEN", False, "CI_WEB_TOKEN missing or shorter than 16 chars"))

    # 2. Tiers sanity
    if cfg.tiers:
        summary = ", ".join(f"{k}({v.cpus}C/{v.memory_mb}MiB)" for k, v in cfg.tiers.items())
        items.append(CheckItem("tiers", True, summary))
    else:
        items.append(CheckItem("tiers", False, "at least one logical tier must be configured"))

    # 3. Local SQLite & logs directories writable
    for label, p in [("db_path", Path(cfg.db_path).parent), ("logs_dir", Path(cfg.logs_dir))]:
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".preflight-write-test"
            probe.write_text("ok", encoding="ascii")
            probe.unlink(missing_ok=True)
            items.append(CheckItem(label, True, f"writable ({p})"))
        except OSError as exc:
            items.append(CheckItem(label, False, f"not writable ({p}): {exc}"))

    # 4. Storage backend checks
    if cfg.storage.backend == "oss":
        missing_oss = [
            k
            for k, v in [
                ("oss_bucket", cfg.storage.oss_bucket),
                ("oss_endpoint", cfg.storage.oss_endpoint),
                ("OSS_ACCESS_KEY_ID", cfg.storage.oss_access_key_id),
                ("OSS_ACCESS_KEY_SECRET", cfg.storage.oss_access_key_secret),
            ]
            if not v
        ]
        if missing_oss:
            items.append(CheckItem("storage.oss", False, f"missing: {', '.join(missing_oss)}"))
        elif verify_remotes:
            ok, msg = await build_storage(cfg).health_check()
            items.append(CheckItem("storage.oss", ok, msg))
        else:
            items.append(
                CheckItem("storage.oss", True, f"configured ({cfg.storage.oss_bucket} @ {cfg.storage.oss_endpoint})")
            )
    else:
        ok, msg = await build_storage(cfg).health_check()
        items.append(CheckItem("storage.local", ok, msg))

    # 5. GitHub sync / Merge Train checks (GitHub App .pem auth)
    if cfg.github_sync.enabled:
        if not cfg.github_sync.repo and not cfg.github_sync.remote_url:
            items.append(CheckItem("github_sync", False, "enabled but repo/remote_url is empty"))
        elif cfg.github_sync.repo:
            missing_app = [
                k
                for k, v in [
                    ("app_id", cfg.github_sync.app_id),
                    ("installation_id", cfg.github_sync.installation_id),
                    ("private_key_path", cfg.github_sync.private_key_path),
                ]
                if not v
            ]
            if missing_app:
                items.append(
                    CheckItem(
                        "github_sync",
                        False,
                        f"GitHub App config missing for {cfg.github_sync.repo}: {', '.join(missing_app)}",
                    )
                )
            elif not Path(cfg.github_sync.private_key_path).is_file():
                items.append(
                    CheckItem(
                        "github_sync",
                        False,
                        f"GitHub App private key not found: {cfg.github_sync.private_key_path}",
                    )
                )
            elif verify_remotes:
                auth = GitHubAppAuth(
                    app_id=cfg.github_sync.app_id,
                    installation_id=cfg.github_sync.installation_id,
                    private_key_path=Path(cfg.github_sync.private_key_path),
                    repo=cfg.github_sync.repo,
                )
                ok, msg = await auth.probe_write_access(cfg.github_sync.target_branch)
                items.append(CheckItem("github_sync", ok, msg))
            else:
                items.append(
                    CheckItem(
                        "github_sync",
                        True,
                        f"GitHub App #{cfg.github_sync.app_id} configured ({cfg.github_sync.repo} -> {cfg.github_sync.target_branch})",
                    )
                )
        else:
            items.append(
                CheckItem(
                    "github_sync",
                    True,
                    f"read-only sync ({cfg.github_sync.remote_url} -> {cfg.github_sync.target_branch})",
                )
            )
    else:
        items.append(CheckItem("github_sync", True, "disabled", fatal=False))

    # 6. Alerts webhook
    if cfg.alerts.enabled:
        if cfg.alerts.webhook_url.startswith(("http://", "https://")):
            items.append(CheckItem("alerts", True, f"enabled ({cfg.alerts.webhook_kind})"))
        else:
            items.append(CheckItem("alerts", False, "alerts enabled but CI_ALERT_WEBHOOK_URL is missing/invalid"))

    # 7. Vue SPA static directory check (non-fatal warning in dev)
    static_index = Path(__file__).resolve().parent / "static" / "index.html"
    if static_index.is_file():
        items.append(CheckItem("admin_ui_static", True, f"ready ({static_index.parent})", fatal=False))
    else:
        items.append(CheckItem("admin_ui_static", False, "ui not built yet (run npm run build in ui/)", fatal=False))

    return items


def format_preflight_report(items: list[CheckItem]) -> tuple[bool, str]:
    lines = ["Goldbach CI Master Preflight Check:"]
    failed_fatal = False
    for it in items:
        badge = "OK  " if it.ok else ("WARN" if not it.fatal else "FAIL")
        if not it.ok and it.fatal:
            failed_fatal = True
        lines.append(f"  [{badge}] {it.name:<24} {it.detail}")
    return (not failed_fatal), "\n".join(lines)
