#!/usr/bin/env python3
"""Fully automated Lean proof merge train from control-plane vault to goldbach-proofs.

Pulls verified, unarchived proofs from `/api/v1/worker/archive/pending`, batches
them into clean per-proof commits using `114`'s existing `ProofGit` & `GitHubApp`,
opens a batch PR (MR) on `CGandGameEngineLearner/goldbach-proofs`, auto-merges it
into `main`, refreshes `/opt/goldbach-ci/proof-bases/current`, and acknowledges
the archived commit SHA + PR URL back to `/api/v1/worker/archive/ack`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError

from control_plane_ingress import ControlPlaneClient, load_token

LOG = logging.getLogger("goldbach.control_plane_merge_train")

PROOF_FILE_RE = re.compile(r"^lean/Conjectures/[A-Za-z0-9_/]+\.lean$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_AUTHOR_RE = re.compile(r"[^A-Za-z0-9._ -]+")


def git_blob_sha(content: bytes) -> str:
    return hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()


def _sanitize_author(handle: str) -> tuple[str, str]:
    clean = SAFE_AUTHOR_RE.sub("", str(handle or "").strip())[:64].strip() or "goldbach-ci"
    email_local = re.sub(r"[^A-Za-z0-9._-]+", "-", clean).strip("-") or "goldbach-ci"
    return clean, f"{email_local}@users.noreply.github.com"


def validate_archive_item(item: dict[str, Any]) -> tuple[dict[str, bytes], str] | None:
    """Validate file paths & SHA-256 integrity of a pending archive proof."""
    mod = str(item.get("module") or "").strip()
    entry_file = str(item.get("entry_file") or "").strip()
    entry_sha = str(item.get("entry_sha256") or "").strip().lower()
    files = item.get("files") or {}
    expected_map = item.get("files_sha256") or {}

    if not mod or not entry_file or not HEX64_RE.fullmatch(entry_sha):
        LOG.warning("Skipping malformed archive item: module=%r entry_file=%r", mod, entry_file)
        return None
    if not isinstance(files, dict) or entry_file not in files:
        LOG.warning("Skipping archive item %s: missing entry_file %s", mod, entry_file)
        return None

    encoded_files: dict[str, bytes] = {}
    for rel, text in sorted(files.items()):
        rel_str = str(rel or "").strip()
        if not PROOF_FILE_RE.fullmatch(rel_str) or ".." in Path(rel_str).parts:
            LOG.warning("Skipping archive item %s: disallowed path %r", mod, rel_str)
            return None
        raw = str(text).encode("utf-8")
        actual = hashlib.sha256(raw).hexdigest()
        expected = str(expected_map.get(rel_str) or "").strip().lower()
        if expected and actual != expected:
            LOG.error("SHA-256 mismatch for %s (%s): expected=%s actual=%s", mod, rel_str, expected, actual)
            return None
        encoded_files[rel_str] = raw

    if hashlib.sha256(encoded_files[entry_file]).hexdigest() != entry_sha:
        LOG.error("Entry SHA-256 mismatch for %s (%s)", mod, entry_file)
        return None
    return encoded_files, entry_sha


def build_commit_message(item: dict[str, Any]) -> str:
    task_id = str(item.get("task_id") or "").strip() or "unknown-task"
    module = str(item.get("module") or "").strip()
    kind = str(item.get("kind") or "prove").strip()
    sub_id = str(item.get("submission_id") or "").strip()
    entry_sha = str(item.get("entry_sha256") or "").strip()
    model = str(item.get("model") or "").strip()
    harness = str(item.get("harness") or "").strip()
    manifest = item.get("manifest") if isinstance(item.get("manifest"), dict) else {}
    judge = (manifest.get("source_judge") or {}).get("engine") or manifest.get("engine") or "leck"

    lines = [
        f"Verify {task_id} ({module})",
        "",
        f"Kind: {kind}",
        f"Control-Plane-Submission: {sub_id}",
        f"Entry-SHA256: {entry_sha}",
        f"Source-Judge: {judge}",
    ]
    if model:
        lines.append(f"Model: {model}")
    if harness:
        lines.append(f"Harness: {harness}")
    return "\n".join(lines) + "\n"


def build_pr_body(items: list[dict[str, Any]], branch: str) -> str:
    rows = [
        "## Automated Lean Proof Merge Train",
        "",
        f"Batch branch: `{branch}` ({len(items)} verified proof(s) from control-plane vault).",
        "",
        "| Task | Module | Kind | Author | Model | Entry SHA-256 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for it in items:
        rows.append(
            f"| `{it.get('task_id', '')}` | `{it.get('module', '')}` | `{it.get('kind', 'prove')}` "
            f"| `{it.get('author_handle', 'goldbach-ci')}` | `{it.get('model', '') or '-'}` "
            f"| `{str(it.get('entry_sha256', ''))[:16]}` |"
        )
    rows.append("")
    rows.append("All proofs in this batch were independently verified by Leck / Lean 4.36.0 prior to boarding.")
    return "\n".join(rows) + "\n"


def _find_existing_commit_sha(app: Any, repo_api_path: str, start_sha: str, file_path: str) -> str:
    try:
        commits = app.request("GET", f"{repo_api_path}/commits?sha={start_sha}&path={file_path}&per_page=1")
        if isinstance(commits, list) and commits and HEX40_RE.fullmatch(str(commits[0].get("sha", ""))):
            return str(commits[0]["sha"])
    except Exception as exc:
        LOG.warning("Failed to look up existing commit for %s: %s", file_path, exc)
    return start_sha


def _push_branch(repo: Any, commit_sha: str, branch: str) -> None:
    res = repo.git("push", "--porcelain", repo.url, f"{commit_sha}:refs/heads/{branch}", remote=True, check=False)
    if res.returncode != 0:
        stderr = res.stderr.decode("utf-8", "replace").strip()
        stdout = res.stdout.decode("utf-8", "replace").strip()
        raise OSError(f"Failed to push train branch {branch}: {stdout} {stderr}".strip())


def run_merge_train(
    *,
    client: ControlPlaneClient,
    app: Any,
    repo: Any,
    repo_api_path: str = "/repos/CGandGameEngineLearner/goldbach-proofs",
    mode: str = "pr",
    batch_size: int = 16,
    dry_run: bool = False,
    can_use_pr: bool | None = None,
    on_merged: Any = None,
) -> dict[str, Any]:
    """Execute one merge train cycle: fetch pending -> build batch -> PR/merge -> refresh -> ack."""
    resp = client.call("GET", "/api/v1/worker/archive/pending", params={"limit": str(batch_size)})
    pending = resp.get("proofs") or []
    if not pending:
        return {"status": "empty", "archived": 0, "pr_url": "", "merged_sha": ""}

    valid_items: list[tuple[dict[str, Any], dict[str, bytes]]] = []
    for item in pending:
        checked = validate_archive_item(item)
        if checked is not None:
            valid_items.append((item, checked[0]))
    if not valid_items:
        return {"status": "no_valid_items", "archived": 0, "pr_url": "", "merged_sha": ""}

    start = parent = repo.fetch()
    all_paths: set[str] = set()
    for _, files in valid_items:
        all_paths.update(files.keys())
    entries = repo.entries(start, all_paths)

    staged_files: dict[str, bytes] = {}
    reconciled_acks: list[dict[str, str]] = []
    new_items: list[dict[str, Any]] = []
    new_commits: list[tuple[str, str]] = []  # (module, commit_sha)

    for item, sources in valid_items:
        mod = item["module"]
        entry_file = item["entry_file"]

        # Check overlap within current batch
        overlap = staged_files.keys() & sources.keys()
        if overlap:
            if all(staged_files[p] == sources[p] for p in overlap):
                reconciled_acks.append({"module": mod, "commit_sha": parent, "pr_url": ""})
            else:
                LOG.warning("Skipping %s: path conflict with earlier proof in same train batch", mod)
            continue

        # Check overlap with existing main tree
        existing_overlap = entries.keys() & sources.keys()
        if existing_overlap:
            identical = all(
                entries.get(p, {}).get("type") == "blob"
                and entries.get(p, {}).get("mode") == "100644"
                and entries.get(p, {}).get("sha") == git_blob_sha(content)
                for p, content in sources.items()
            )
            if identical:
                existing_sha = _find_existing_commit_sha(app, repo_api_path, start, entry_file)
                LOG.info("Reconciled %s: already archived on main at %s", mod, existing_sha[:12])
                reconciled_acks.append({"module": mod, "commit_sha": existing_sha, "pr_url": ""})
            else:
                LOG.warning("Skipping %s: target path already exists on main with different content", mod)
            continue

        # Check non-directory ancestor conflict
        bad_ancestor = False
        for rel in sources:
            for anc in Path(rel).parents:
                anc_str = anc.as_posix()
                if anc_str != "." and anc_str in entries and entries[anc_str].get("type") != "tree":
                    LOG.warning("Skipping %s: non-directory ancestor %s on main", mod, anc_str)
                    bad_ancestor = True
                    break
            if bad_ancestor:
                break
        if bad_ancestor:
            continue

        author_name, author_email = _sanitize_author(item.get("author_handle") or "goldbach-ci")
        msg = build_commit_message(item)
        if not dry_run:
            parent = repo.append(parent, sources, msg, author_name, author_email)
        for p, content in sources.items():
            staged_files[p] = content
        new_items.append(item)
        new_commits.append((mod, parent))

    if dry_run:
        return {
            "status": "dry_run",
            "would_archive": len(new_items),
            "reconciled": len(reconciled_acks),
            "pr_url": "",
            "merged_sha": "",
        }

    pr_url = ""
    merged_sha = ""
    acks: list[dict[str, str]] = list(reconciled_acks)

    if new_items and parent != start:
        use_pr = mode == "pr" and (True if can_use_pr is None else can_use_pr)
        if use_pr:
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
            branch = f"train/cp-{stamp}-{parent[:8]}"
            _push_branch(repo, parent, branch)
            first_tid = new_items[0].get("task_id") or new_items[0]["module"]
            suffix = f" (+{len(new_items) - 1} more)" if len(new_items) > 1 else ""
            pr_title = f"train: archive {len(new_items)} verified Lean proof(s) ({first_tid}{suffix})"
            pr_resp = app.request(
                "POST",
                f"{repo_api_path}/pulls",
                {
                    "title": pr_title,
                    "head": branch,
                    "base": "main",
                    "body": build_pr_body(new_items, branch),
                },
            )
            pr_number = pr_resp["number"]
            pr_url = str(pr_resp.get("html_url") or "")
            merge_resp = app.request(
                "PUT",
                f"{repo_api_path}/pulls/{pr_number}/merge",
                {
                    "sha": parent,
                    "merge_method": "merge",
                    "commit_title": f"Merge proof train #{pr_number} ({len(new_items)} verified proof(s))",
                },
            )
            merged_sha = str(merge_resp.get("sha") or parent)
            try:
                app.request("DELETE", f"{repo_api_path}/git/refs/heads/{branch}")
            except Exception as exc:
                LOG.warning("Non-fatal: unable to delete merged train branch %s: %s", branch, exc)
            LOG.info("Merged automated proof train PR #%s -> %s (%d proofs)", pr_number, merged_sha[:12], len(new_items))
        else:
            repo.push(parent)
            merged_sha = parent
            LOG.info("Fast-forwarded proof train directly to main -> %s (%d proofs)", merged_sha[:12], len(new_items))

        for mod, commit_sha in new_commits:
            acks.append({"module": mod, "commit_sha": merged_sha if use_pr else commit_sha, "pr_url": pr_url})

        if on_merged is not None and merged_sha:
            try:
                on_merged(merged_sha)
            except Exception:
                LOG.exception("Post-merge proof-base refresh failed (commit %s already on main)", merged_sha)

    if acks:
        client.call("POST", "/api/v1/worker/archive/ack", body={"archived": acks})

    return {
        "status": "merged" if new_items else ("reconciled" if reconciled_acks else "skipped"),
        "archived": len(acks),
        "new_proofs": len(new_items),
        "reconciled": len(reconciled_acks),
        "pr_url": pr_url,
        "merged_sha": merged_sha,
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", default=os.environ.get("GOLDBACH_CONTROL_PLANE_URL", ""))
    parser.add_argument("--token", default=os.environ.get("GOLDBACH_CONTROL_PLANE_TOKEN", ""))
    parser.add_argument("--token-file", default=os.environ.get("GOLDBACH_CONTROL_PLANE_TOKEN_FILE", ""))
    parser.add_argument("--private-key", default=os.environ.get("GOLDBACH_GITHUB_APP_KEY", ""))
    parser.add_argument("--store", default=os.environ.get("GOLDBACH_PROOF_BASES_DIR", "/opt/goldbach-ci/proof-bases"))
    parser.add_argument("--cache", default=os.environ.get("GOLDBACH_TRAIN_GIT_CACHE", "/var/lib/goldbach-ci-control-plane/train.git"))
    parser.add_argument("--lock", default=os.environ.get("GOLDBACH_TRAIN_LOCK", "/var/lib/goldbach-ci-control-plane/train.lock"))
    parser.add_argument("--mode", choices=("pr", "direct"), default=os.environ.get("GOLDBACH_TRAIN_MODE", "pr"))
    parser.add_argument("--batch-size", type=int, default=int(os.environ.get("GOLDBACH_TRAIN_BATCH_SIZE", "16")))
    parser.add_argument(
        "--refresh-proof-base",
        action="store_true",
        default=os.environ.get("GOLDBACH_TRAIN_REFRESH_PROOF_BASE", "true").strip().lower() in ("1", "true", "yes"),
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    token = load_token(args.token, args.token_file)
    if not args.server or not token or not args.private_key:
        parser.error("--server, --token/--token-file, and --private-key are required")

    lock_path = Path(args.lock)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOG.info("Another merge train run is active; exiting cleanly")
            return 0

        from github_app import GitHubApp, INSTALLATION_ID
        from github_revision import REPO
        from proof_git import ProofGit

        client = ControlPlaneClient(args.server, token)
        # Quick pre-check before touching GitHub App token / Git fetch
        probe = client.call("GET", "/api/v1/worker/archive/pending", params={"limit": "1"})
        if not (probe.get("proofs") or []):
            return 0

        perms = {"contents": "read", "pull_requests": "read"} if args.dry_run else {
            "contents": "write",
            "pull_requests": "write",
        }
        app = GitHubApp(args.private_key, permissions=perms, request_interval=0.35)
        can_use_pr = False
        if not args.dry_run:
            installation = app.app_request("GET", f"/app/installations/{INSTALLATION_ID}")
            inst_perms = installation.get("permissions") or {}
            if inst_perms.get("contents") != "write":
                LOG.warning("GitHub App installation lacks contents:write; deferring train")
                return 0
            can_use_pr = inst_perms.get("pull_requests") == "write"
            if args.mode == "pr" and not can_use_pr:
                LOG.warning("GitHub App lacks pull_requests:write; falling back to direct mode")
                app = GitHubApp(args.private_key, permissions={"contents": "write", "pull_requests": "read"}, request_interval=0.35)

        store_dir = Path(args.store)

        def refresh_base(merged_sha: str) -> None:
            if not args.refresh_proof_base or not (store_dir / "current").exists():
                return
            import merge_proofs

            base = (store_dir / "current").resolve(strict=True)
            merge_proofs.snapshot_for(store_dir, base, merged_sha, proof_only=True)
            pub_src = store_dir / "current/verified-imports.json"
            pub_dst = Path("/var/lib/goldbach-public-imports/verified-imports.json")
            if pub_src.is_file() and pub_dst.parent.is_dir():
                tmp = pub_dst.with_name("index.train.tmp")
                tmp.write_bytes(pub_src.read_bytes())
                tmp.chmod(0o644)
                tmp.replace(pub_dst)
            LOG.info("Refreshed local proof-bases/current to %s", merged_sha[:12])

        with tempfile.TemporaryDirectory(prefix="gb-train-idx-", dir=lock_path.parent) as tmp:
            repo = ProofGit(Path(args.cache), Path(tmp) / "index", app)
            summary = run_merge_train(
                client=client,
                app=app,
                repo=repo,
                repo_api_path=REPO,
                mode=args.mode,
                batch_size=args.batch_size,
                dry_run=args.dry_run,
                can_use_pr=can_use_pr,
                on_merged=refresh_base,
            )
            LOG.info("Merge train finished: %s", json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
