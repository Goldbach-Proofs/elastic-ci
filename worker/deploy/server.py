import bisect
import hashlib
import hmac
import ipaddress
import json
import gzip
import os
import re
import sqlite3
import ssl
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import datetime
from functools import lru_cache
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import BoundedSemaphore, Lock, Thread
from urllib.parse import parse_qs, urlsplit

from desk import Desk, QUEUE_BATCH, canonical_handle, model_catalog_payload
from github_identity import GithubDeviceAuth, GithubProofError
import reductions
from landau import BASELINE, exponent_record
from presence import SitePresence
from zhihu_oauth import BASE as ZHIHU_PATH, ZhihuOAuth
import qr
import sponsors

SPONSOR_UPLOAD_SLOT = BoundedSemaphore(1)

ROOT = Path(__file__).resolve().parent
SITE_REVISION_FILE = ROOT / ".site-revision"
SITE_REVISION = SITE_REVISION_FILE.read_text(encoding="ascii").strip() if SITE_REVISION_FILE.is_file() else None
CREDS = Path(os.environ["CREDENTIALS_DIRECTORY"])
SECRET = (CREDS / "webhook").read_bytes().strip()
DB = Path(os.environ["STATE_DIRECTORY"]) / "verdicts.sqlite3"
oauth_credential = CREDS / "zhihu-oauth"
github_client_id = os.environ.get("GOLDBACH_GITHUB_CLIENT_ID")
GITHUB_DEVICE = GithubDeviceAuth(DB.with_name("github-device.sqlite3"), github_client_id) if github_client_id else None
ZHIHU = ZhihuOAuth(DB.with_name("contributor-links.sqlite3"), json.loads(oauth_credential.read_bytes())
                   if oauth_credential.is_file() else None, github_device=GITHUB_DEVICE)
LIVE_RELEASE = Path("/opt/goldbach-catalogues/current")
CATALOGUE_ROOT = LIVE_RELEASE.resolve(strict=True) if LIVE_RELEASE.is_symlink() else ROOT
RELEASE_SHA = (CATALOGUE_ROOT / "revision").read_text() if CATALOGUE_ROOT != ROOT else None
def catalogue_openings():
    """Recover first public appearance from activated catalogue snapshots."""
    if not RELEASE_SHA:
        return {}
    history_file = CATALOGUE_ROOT / "history.json"
    history = json.loads(history_file.read_bytes())
    snapshots = [(entry["sha"], int(datetime.fromisoformat(entry["at"]).timestamp()))
                 for entry in history]
    # The initial snapshot predates the history log. Its history file was written at bootstrap.
    for snapshot in CATALOGUE_ROOT.parent.iterdir():
        log = snapshot / "history.json"
        if re.fullmatch(r"[a-f0-9]{40}", snapshot.name) and log.is_file() and json.loads(log.read_bytes()) == []:
            snapshots.append((snapshot.name, int(log.stat().st_mtime)))
    openings = {}
    for sha, opened_at in sorted(snapshots, key=lambda snapshot: snapshot[1]):
        snapshot = CATALOGUE_ROOT.parent / sha
        if not snapshot.is_dir():
            continue
        goldbach = json.loads((snapshot / "gaps.json").read_bytes())
        problem_file = snapshot / "problems.json"
        problems = json.loads(problem_file.read_bytes()) if problem_file.is_file() else {}
        for problem in (goldbach, *problems.values()):
            for gap in problem["gaps"]:
                openings.setdefault(gap["id"], opened_at)
    return openings


OPENINGS = catalogue_openings()
GOLDBACH_CATALOGUE = json.loads((CATALOGUE_ROOT / "gaps.json").read_text(encoding="utf-8"))
GAPS = GOLDBACH_CATALOGUE["gaps"]
DESK = Desk(DB, GAPS, SECRET, OPENINGS)
PROBLEM_FILE = CATALOGUE_ROOT / "problems.json"
PROBLEMS = json.loads(PROBLEM_FILE.read_text(encoding="utf-8")) if PROBLEM_FILE.exists() else {}
PUBLIC_SITE = "https://www.movan.tech/goldbach/"
problem_ids = set(gap["id"] for gap in GAPS)
for slug, problem in PROBLEMS.items():
    if slug in {"goldbach", DB.stem} or not re.fullmatch(r"[a-z]+(?:-[a-z]+)*", slug):
        raise ValueError(f"Invalid problem slug: {slug}")
    for gap in problem["gaps"]:
        if gap["id"] in problem_ids or not gap["id"].startswith(f"L-{slug}-"):
            raise ValueError(f"Invalid or duplicate task: {gap['id']}")
        problem_ids.add(gap["id"])
DESKS = {"goldbach": DESK, **{
    slug: Desk(DB.with_name(slug + ".sqlite3"), problem["gaps"], SECRET, OPENINGS, slug=slug)
    for slug, problem in PROBLEMS.items()
}}
GAP_DESKS = {
    gap_id: slug for slug, desk in DESKS.items() for gap_id in desk.gaps
}

def gap_desk(gap):
    slug = GAP_DESKS.get(gap)
    if slug is None:
        child = reductions.GENERATED_ID.fullmatch(gap)
        slug = child[1] if child else None
    return DESKS.get(slug)


PRESENCE = SitePresence(DESKS.values())
PAGE_VIEWS_DB = DB.with_name("page-views.sqlite3")
IP_KEY_PATH = DB.with_name("ip-count.key")
if not IP_KEY_PATH.exists():
    with os.fdopen(os.open(IP_KEY_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as key_file:
        key_file.write(os.urandom(32))
IP_KEY = IP_KEY_PATH.read_bytes()
if len(IP_KEY) != 32:
    raise ValueError("Invalid IP statistics key")
with closing(sqlite3.connect(PAGE_VIEWS_DB, timeout=10)) as conn, conn:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("CREATE TABLE IF NOT EXISTS visitor_ips (digest BLOB PRIMARY KEY) WITHOUT ROWID")
    conn.execute("CREATE TABLE IF NOT EXISTS page_views (source TEXT PRIMARY KEY, total INTEGER NOT NULL)")
    conn.execute("INSERT OR IGNORE INTO page_views VALUES ('live', 0)")

def read_presence_counts(visitor=None):
    counts = PRESENCE.snapshot(visitor)
    try:
        with closing(sqlite3.connect(PAGE_VIEWS_DB, timeout=10)) as conn:
            counts["page_views"] = conn.execute("SELECT sum(total) FROM page_views").fetchone()[0]
            counts["unique_ips"] = conn.execute("SELECT count(*) FROM visitor_ips").fetchone()[0]
    except sqlite3.Error:
        counts["page_views"] = counts["unique_ips"] = None
    return counts


# Cache the initial HTML counts so page rendering does not wait for SQLite.
PRESENCE_COUNTS = read_presence_counts()


def refresh_presence_counts():
    global PRESENCE_COUNTS
    while True:
        time.sleep(10)
        PRESENCE_COUNTS = read_presence_counts()


Thread(target=refresh_presence_counts, name="presence-counts", daemon=True).start()


# Community invites are rendered from their URLs, so rotating a group code only needs a new URL.
WECHAT_GROUP_URL = "https://c.weixin.com/g/M2xKdhuKxXCTUDjX"
QQ_GROUP_URL = "https://qm.qq.com/q/eAQDwyyGmQ"
CORE_TEAM_FORM_URL = ("https://www.feishu.cn/share/base/form/shrcnkmRyY5uniJ1D4VF3YU5wmc"
                      "?share_link_type=qrcode&ccm_open_type=form_qrcode")
QR_CODES = {
    "/discussion-wechat-qr.svg": (WECHAT_GROUP_URL, "wechat"),
    "/discussion-qr.svg": (QQ_GROUP_URL, "qq"),
    "/core-team-signup.svg": (CORE_TEAM_FORM_URL, "plain"),
}


@lru_cache(maxsize=None)
def qr_asset(path):
    url, style = QR_CODES[path]
    return qr.svg(url, style=style).encode("utf-8")


@lru_cache(maxsize=None)
def qr_matrix(path):
    return qr.matrix_payload(QR_CODES[path][0])


def qr_tile(path, css_class, alt, prefix):
    """Invite tile drawn by the browser from the packed matrix; the SVG endpoint is the fallback."""
    matrix, size = qr_matrix(path)
    return (f'<div class="community-qr {css_class}" role="img" aria-label="{alt}"'
            f' data-qr="{matrix}" data-qr-size="{size}" data-qr-style="{QR_CODES[path][1]}">'
            f'<noscript><img src="{prefix}{path[1:]}" alt="{alt}"></noscript></div>')


ASSETS = {
    "/stage-results.html": "text/html",
    "/stage-results.png": "image/png",
    "/agent-icons.svg": "image/svg+xml",
    sponsors.STYLE: "text/css",
    sponsors.SCRIPT: "text/javascript",
    "/wechat.svg": "image/svg+xml",
    "/afdian-logo.png": "image/png",
    "/discussion-qr.svg": "image/svg+xml",
    "/discussion-wechat-qr.svg": "image/svg+xml",
    "/core-team-signup.svg": "image/svg+xml",
    "/discussion.js": "text/javascript",
    "/presence.js": "text/javascript",
    "/goldbach-icon.svg": "image/svg+xml",
    "/site.css": "text/css",
    "/site.js": "text/javascript",
    "/join.txt": "text/plain",
    "/join-zh.txt": "text/plain",
}

def asset_version(name):
    path = ROOT / name
    return hashlib.sha256(path.read_bytes()).hexdigest()[:8] if path.exists() else ""


ASSET_VERSIONS = {
    name: asset_version(name)
    for name in (
        "site.css",
        "site.js",
        "agent-icons.svg",
        "presence.js",
        "discussion.js",
        "goldbach-icon.svg",
        "wechat.svg",
    )
} | {path[1:]: hashlib.sha256(qr_asset(path)).hexdigest()[:8] for path in QR_CODES}


def version_assets(page, prefix=""):
    for name, version in ASSET_VERSIONS.items():
        if version:
            page = page.replace(f'"{prefix}{name}"', f'"{prefix}{name}?v={version}"')
    return page


@lru_cache(maxsize=16)
def compressed_asset(content):
    return gzip.compress(content, compresslevel=6, mtime=0)


DISCUSSION_EXPIRES = datetime.fromisoformat("2026-12-06T00:00:00+08:00")


def qq_discussion_copy(lang):
    zh = lang == "zh"
    return {
        "short": "扫码进 QQ 群" if zh else "Join the QQ group",
        "label": "扫码进 QQ 群" if zh else "Join the QQ group",
        "name": "知乎 AI4S 讨论组（哥德巴赫猜想）" if zh else "Zhihu AI4S Goldbach discussion group",
        "number": "QQ群号 702562546" if zh else "QQ group number 702562546",
        "alt": "QQ 群 702562546 加群二维码" if zh else "QR code to join QQ group 702562546",
    }


def wechat_discussion_copy(lang):
    if time.time() >= DISCUSSION_EXPIRES.timestamp():
        return None
    zh = lang == "zh"
    cutoff = DISCUSSION_EXPIRES.date()
    return {
        "short": "扫码进微信群" if zh else "WeChat group",
        "label": "扫码进群 · 讨论进度" if zh else "Join WeChat group",
        "name": "知乎 AI4S 讨论组（哥猜 5 群）" if zh else "Zhihu AI4S Goldbach group 5",
        "validity": f"{cutoff.month} 月 {cutoff.day} 日前有效" if zh else f"Valid before {cutoff:%Y-%m-%d} (UTC+8)",
        "alt": "知乎 AI4S 讨论组（哥猜 5 群）微信群二维码" if zh else "WeChat QR code for the Zhihu AI4S Goldbach discussion group 5",
    }


def core_team_copy(lang):
    if lang == "zh":
        return {
            "title": "中心组报名",
            "short_desc": "数学研究者制定路线 · 开发者维护设施",
            "intro": "中心组由数学界专业人士和软件开发者组成。",
            "research": "数学专业研究者负责制定研究路线、拆解子命题证明任务，并动态调整证明路线。",
            "development": "软件开发者负责维护网站的基础设施。",
            "caption": "扫码报名中心组",
        }
    return {
        "title": "Join the core team",
        "short_desc": "Math researchers plan routes · developers maintain the site",
        "intro": "The core team brings together professional mathematics researchers and software developers.",
        "research": "Mathematics researchers set the research direction, break it into proof tasks, and adjust the roadmap as results come in.",
        "development": "Software developers maintain the website infrastructure.",
        "caption": "Scan to apply",
    }


def presence_widget(lang, prefix, *, variant="inline"):
    zh = lang == "zh"
    counts = {**PRESENCE_COUNTS, "visitors": PRESENCE.visitor_count()}
    def number(key):
        value = counts[key]
        return f"{value:,}" if isinstance(value, int) else "—"

    visitors = "在线访客" if zh else "Visitors"
    agents = "在研 Agent" if zh else "Agents"
    views = "累计浏览" if zh else "Views"
    ips = "独立 IP" if zh else "Unique IPs"
    heading = "研究台实时统计" if zh else "Live desk stats"
    detail = ("累计浏览量统计首页、问题目录和研究页的成功访问，刷新也计一次。近 90 秒内浏览可见页面的浏览器，同一域名多标签合计一次。"
              "累计独立 IP 包含历史日志中可确认的页面访问，两个域名下同一来源 IP 合计一次。"
              "在研 Agent 按尚未提交且有效的任务租约计，每份一席。每 30 秒刷新。" if zh else
              "Page views count successful loads of the home, directory and research pages, including reloads. "
              "Online visitors have a visible page in the last 90 seconds. Tabs on the same domain count once. "
              "Unique IPs include historical page visits matched to access logs. Each source IP counts once across both domains. "
              "Each active, unsubmitted research lease counts as one agent seat. Updates every 30 seconds.")
    title_html = f'<strong class="presence-heading">{heading}</strong>' if variant == "footer" else ""
    return (
        f'<details class="presence-widget presence-{variant}" data-endpoint="{prefix}api/presence">'
        f'<summary>{title_html}<span class="presence-items">'
        f'<span><i aria-hidden="true"></i>{visitors} <b data-count="visitors">{number("visitors")}</b></span>'
        f'<span>{agents} <b data-count="agents">{number("agents")}</b></span>'
        f'<span>{views} <b data-count="page_views">{number("page_views")}</b></span>'
        f'<span>{ips} <b data-count="unique_ips">{number("unique_ips")}</b></span>'
        f'</span></summary><p>{detail}</p></details>'
    )


def hero_community_card(lang, prefix):
    zh = lang == "zh"
    wechat = wechat_discussion_copy(lang)
    qq = qq_discussion_copy(lang)
    core = core_team_copy(lang)
    stats = f'<div class="desk-rail-stats">{presence_widget(lang, prefix, variant="footer")}</div>'
    items = []
    if wechat:
        items.append(
            f'<details class="community-item" id="wechat-discussion" open aria-label="{wechat["name"]}">'
            f'<summary class="community-summary"><img class="wechat-mark" src="{prefix}wechat.svg" width="22" height="22" alt="">'
            f'<span>{wechat["short"]}</span><i aria-hidden="true"></i></summary>'
            f'<div class="community-item-body"><div class="community-copy">'
            f'<strong class="community-title"><img class="wechat-mark" src="{prefix}wechat.svg" width="22" height="22" alt="">{wechat["label"]}</strong>'
            f'<p>{wechat["name"]}</p><small>{wechat["validity"]}</small></div>'
            f'{qr_tile("/discussion-wechat-qr.svg", "discussion-code", wechat["alt"], prefix)}'
            f'</div></details>'
        )
    if qq:
        items.append(
            f'<details class="community-item" id="qq-discussion" open aria-label="{qq["name"]}">'
            f'<summary class="community-summary">'
            f'<span>{qq["short"]}</span><i aria-hidden="true"></i></summary>'
            f'<div class="community-item-body"><div class="community-copy">'
            f'<strong class="community-title">{qq["label"]}</strong>'
            f'<p>{qq["name"]}</p><small>{qq["number"]}</small></div>'
            f'{qr_tile("/discussion-qr.svg", "discussion-code", qq["alt"], prefix)}'
            f'</div></details>'
        )
    items.append(
        f'<details class="community-item" id="core-team" open aria-label="{core["title"]}">'
        f'<summary class="community-summary"><span class="core-mark" aria-hidden="true">✦</span>'
        f'<span>{core["title"]}</span><i aria-hidden="true"></i></summary>'
        f'<div class="community-item-body"><div class="community-copy">'
        f'<strong class="community-title"><span class="core-mark" aria-hidden="true">✦</span>{core["title"]}</strong>'
        f'<p>{core["short_desc"]}</p><small>{core["caption"]}</small></div>'
        f'{qr_tile("/core-team-signup.svg", "core-qr", core["caption"], prefix)}'
        f'</div></details>'
    )
    label = "研究台统计与社区交流" if zh else "Research desk stats and community"
    return f'<aside class="hero-community desk-rail" aria-label="{label}">{stats}<div class="desk-rail-items">{"".join(items)}</div></aside>'


def site_dock(lang, prefix, *, inline=False):
    zh = lang == "zh"
    wechat = wechat_discussion_copy(lang)
    qq = qq_discussion_copy(lang)
    core = core_team_copy(lang)
    cells = [f'<div class="community-band-cell band-stats">{presence_widget(lang, prefix, variant="footer")}</div>']
    if wechat:
        cells.append(
            f'<div class="community-band-cell band-qr">'
            f'<div class="community-copy"><strong class="community-title"><img class="wechat-mark" src="{prefix}wechat.svg" width="22" height="22" alt="">{wechat["label"]}</strong>'
            f'<p>{wechat["name"]}</p><small>{wechat["validity"]}</small></div>'
            f'{qr_tile("/discussion-wechat-qr.svg", "discussion-code", wechat["alt"], prefix)}'
            f'</div>'
        )
    if qq:
        cells.append(
            f'<div class="community-band-cell band-qr">'
            f'<div class="community-copy"><strong class="community-title">{qq["label"]}</strong>'
            f'<p>{qq["name"]}</p><small>{qq["number"]}</small></div>'
            f'{qr_tile("/discussion-qr.svg", "discussion-code", qq["alt"], prefix)}'
            f'</div>'
        )
    cells.append(
        f'<div class="community-band-cell band-qr">'
        f'<div class="community-copy"><strong class="community-title"><span class="core-mark" aria-hidden="true">✦</span>{core["title"]}</strong>'
        f'<p>{core["short_desc"]}</p><small>{core["intro"]}</small></div>'
        f'{qr_tile("/core-team-signup.svg", "core-qr", core["caption"], prefix)}'
        f'</div>'
    )
    label = "研究台动态与社区交流" if zh else "Research desk stats and community"
    return (
        f'<aside class="community-band{" community-band-inline" if inline else " shell"}" aria-label="{label}">{"".join(cells)}</aside>'
        f'<script src="{prefix}discussion.js" defer></script><script src="{prefix}presence.js" defer></script>'
    )


RANKINGS_PAGE_SIZE = 12
RANKINGS_SNAPSHOTS = {}


def attach_zhihu_profiles(rows):
    if not rows:
        return rows
    profiles = ZHIHU.public_profiles(sorted({row["handle"].lower() for row in rows}))
    enriched = []
    for row in rows:
        profile = profiles.get(row["handle"].lower())
        enriched.append({**row, "zhihu": profile} if profile else dict(row))
    return enriched


def rankings_snapshot(desk):
    cached = RANKINGS_SNAPSHOTS.get(desk)
    if cached and cached[0] > time.monotonic():
        return cached[1]
    desk_status = desk.public_status()
    data = (desk_status["rankings"], desk_status["agent_rankings"])
    RANKINGS_SNAPSHOTS[desk] = (time.monotonic() + 10, data)
    return data


def rankings_page(desk, mode, offset, limit):
    rankings, agent_rankings = rankings_snapshot(desk)
    if mode in ("all_time", "hour"):
        source = rankings[mode]
        items = attach_zhihu_profiles(source[offset : offset + limit])
    else:
        source = agent_rankings.get(mode, [])
        items = source[offset : offset + limit]
    total = len(source)
    return {
        "mode": mode,
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": offset + len(items) < total,
        "items": items,
    }


def verdict_summary(prefix="", *, manifest=False):
    body = f"CAST({prefix}body AS TEXT)"
    fields = [
        f"'lemma_id', json_extract({body}, '$.lemma_id')",
        f"'kind', coalesce(json_extract({body}, '$.kind'),'prove')",
        f"'verdict', json_extract({body}, '$.verdict')",
        f"'run_id', {prefix}run_id",
        f"'run_attempt', {prefix}attempt",
        f"'check_id', json_extract({body}, '$.check_id')",
        f"'head_sha', json_extract({body}, '$.head_sha')",
    ]
    if manifest:
        fields.append(f"'has_manifest', coalesce(json_type({body}, '$.manifest') != 'null', 0)")
    return "json_object(" + ", ".join(fields) + ")"


def research_status(desk=DESK, *, compact=False, board=False, index=False):
    db = desk.db_path
    results = []
    latest = {}
    attempts = 0
    extra = {}
    gaps = []
    if db.exists():
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            if desk is DESKS.get("quadratic-primes"):
                extra["lpf_record"] = exponent_record(desk, conn)
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
                cache_key = None
                cached_verdicts = None
                if board and index:
                    sig = conn.execute("SELECT COUNT(*), MAX(run_id), MAX(attempt) FROM verdicts").fetchone()
                    with VERDICT_SUMMARY_LOCK:
                        cache_key = (desk, DESK_VERDICT_GEN.get(desk, 0), sig[0], sig[1], sig[2])
                        entry = VERDICT_SUMMARY_CACHE.get(desk)
                        if entry and entry[0] == cache_key:
                            cached_verdicts = entry[1]
                if cached_verdicts is not None:
                    results, latest, attempts = cached_verdicts
                else:
                    projection = verdict_summary() if board else "body"
                    results = [json.loads(body) for (body,) in conn.execute(
                        f"SELECT {projection} FROM verdicts ORDER BY run_id DESC, attempt DESC LIMIT ?", (1 if board else 12,)
                    )]
                    payload = "json_remove(CAST(v.body AS TEXT), '$.manifest')" if compact else "v.body"
                    if index:
                        payload = verdict_summary("v.")
                    rows = conn.execute(f"""
                        WITH runs AS (
                            SELECT run_id, attempt,
                                   json_extract(CAST(body AS TEXT), '$.lemma_id') AS lemma,
                                   json_extract(CAST(body AS TEXT), '$.verdict') AS verdict,
                                   coalesce(json_extract(CAST(body AS TEXT), '$.kind'),'prove') AS kind
                            FROM verdicts
                        ), ranked AS (
                            SELECT run_id, attempt, lemma,
                                   ROW_NUMBER() OVER (
                                       PARTITION BY lemma ORDER BY run_id DESC, attempt DESC
                                   ) AS position,
                                   MAX(verdict = 'ACCEPTED' AND kind = 'prove') OVER (PARTITION BY lemma) AS proved,
                                   COUNT(*) OVER (PARTITION BY lemma) AS attempts
                            FROM runs
                        )
                        SELECT lemma, {payload}, proved, attempts FROM ranked
                        JOIN verdicts AS v USING (run_id, attempt) WHERE position = 1
                    """)
                    for lemma, body, proved, count in rows:
                        latest[lemma] = (json.loads(body), bool(proved))
                        attempts += count
                    if not board:
                        desk.annotate_verdicts(results, conn)
                    if not index:
                        desk.annotate_verdicts([result for result, _ in latest.values()], conn)
                    if cache_key is not None:
                        with VERDICT_SUMMARY_LOCK:
                            VERDICT_SUMMARY_CACHE[desk] = (cache_key, (results, latest, attempts))

            descriptors = list(desk.research_gaps(conn))
            settled = {key for key, (_, proved) in latest.items() if proved}
            settled.update(g["id"] for g in descriptors
                           if g.get("assembly") or g.get("refutation", {}).get("status") == "verified")
            resolved = desk.resolution_group(settled)
            now = int(time.time())
            for gap in descriptors:
                key = gap["id"]
                result, proved = latest.get(key, (None, False))
                proved = proved or bool(gap.get("assembly"))
                if key in resolved:
                    gap.update(takes_cuts=False, cut_reason="settled")
                points = None if key in resolved or gap.get("refutation") else desk.points(key, now, conn)
                gaps.append({**gap, "latest": result, "proved": proved, "points": points,
                             "resolved": key in resolved,
                             "route_id": TASK_ROUTE.get(gap.get("route_parent", key), "unclassified")})
    accepted = sum(gap["proved"] for gap in gaps)
    desk_status = desk.public_status()
    rankings = desk_status["rankings"]
    agent_rankings = desk_status["agent_rankings"]
    RANKINGS_SNAPSHOTS[desk] = (time.monotonic() + 10, (rankings, agent_rankings))
    if board:
        all_time_rows = attach_zhihu_profiles(rankings["all_time"][:RANKINGS_PAGE_SIZE])
        hour_rows = attach_zhihu_profiles(rankings["hour"][:RANKINGS_PAGE_SIZE])
        desk_status = {
            **desk_status,
            "rankings": {
                **rankings,
                "all_time": all_time_rows,
                "hour": hour_rows,
                "all_time_total": len(rankings["all_time"]),
                "hour_total": len(rankings["hour"]),
            },
            "agent_rankings": {
                "providers": agent_rankings["providers"][:RANKINGS_PAGE_SIZE],
                "models": agent_rankings["models"][:RANKINGS_PAGE_SIZE],
                "harnesses": agent_rankings["harnesses"][:RANKINGS_PAGE_SIZE],
                "totals": {
                    key: len(agent_rankings[key])
                    for key in ("providers", "models", "harnesses")
                },
            },
        }
    else:
        rows = rankings["all_time"] + rankings["hour"]
        profiles = ZHIHU.public_profiles(sorted({row["handle"].lower() for row in rows}))
        for row in rows:
            profile = profiles.get(row["handle"].lower())
            if profile:
                row["zhihu"] = profile
    return {
        **extra,
        "catalogue_revision": RELEASE_SHA,
        "gaps": gaps,
        **({"tracks": GOLDBACH_CATALOGUE.get("tracks", [])} if desk is DESK else {}),
        "results": results,
        "desk": desk_status,
        "counts": {
            "published": len(gaps),
            "accepted": accepted,
            "open": sum(not g["resolved"] and g.get("refutation", {}).get("status") != "verified" for g in gaps),
            "attempts": attempts,
        },
    }

# Bound the memory used by concurrent full-history renders across all problem desks.
DETAIL_SLOTS = BoundedSemaphore(16)
STATUS_BUILD = BoundedSemaphore(2)
WEB_SNAPSHOTS = {}
SNAPSHOT_TTL = 10
SNAPSHOT_STALE_MAX = 60
DESK_SNAPSHOT_LOCKS = {}
DESK_SNAPSHOT_GEN = {}
DESK_REFRESHING = set()
DESK_REFRESH_LOCK = Lock()
CLAIM_COUNTS_CACHE = {}
CLAIM_COUNTS_TTL = 2
DESK_VERDICT_GEN = {}
VERDICT_SUMMARY_CACHE = {}
VERDICT_SUMMARY_LOCK = Lock()


def invalidate_desk_cache(desk, *, verdicts=False):
    with DESK_REFRESH_LOCK:
        DESK_SNAPSHOT_GEN[desk] = DESK_SNAPSHOT_GEN.get(desk, 0) + 1
        WEB_SNAPSHOTS.pop(desk, None)
    RANKINGS_SNAPSHOTS.pop(desk, None)
    CLAIM_COUNTS_CACHE.pop(desk, None)
    if verdicts:
        with VERDICT_SUMMARY_LOCK:
            DESK_VERDICT_GEN[desk] = DESK_VERDICT_GEN.get(desk, 0) + 1
            VERDICT_SUMMARY_CACHE.pop(desk, None)


def desk_claim_counts(desk):
    now_mono = time.monotonic()
    cached = CLAIM_COUNTS_CACHE.get(desk)
    if cached and cached[0] > now_mono:
        return cached[1]
    with desk.transaction() as conn:
        counts = desk.claim_counts(conn, int(time.time()))
    CLAIM_COUNTS_CACHE[desk] = (time.monotonic() + CLAIM_COUNTS_TTL, counts)
    return counts


def accepts_gzip(value):
    for item in value.split(","):
        coding, _, params = item.strip().lower().partition(";")
        if coding.strip() == "gzip":
            return not params or bool(re.fullmatch(r"\s*q\s*=\s*(?:1(?:\.0{0,3})?|0\.\d{0,2}[1-9]\d{0,2})\s*", params))
    return False


TASK_DETAIL_FIELDS = (
    "id", "statement", "brief", "source", "file", "imports", "cuts", "cut_origin",
    "takes_cuts", "cut_reason", "depth", "reductions_live", "refutation", "assembly",
)
BOARD_TASK_FIELDS = (
    "plain_statement", "route_id", "route_parent", "track", "program", "role", "depends_on",
    "parallel", "challenge_only",
)


def task_index(gap, *, delta):
    row = {key: gap[key] for key in ("id", "proved", "points", "resolved")}
    latest = gap.get("latest")
    row["latest"] = None
    if latest:
        link = {"run_id": latest["run_id"]}
        check_id = latest.get("check_id")
        if type(check_id) is int and 0 < check_id < 2**53:
            link["check_id"] = check_id
        elif latest.get("head_sha"):
            link["head_sha"] = latest["head_sha"]
        row["latest"] = link
    row["claims_closed"] = bool(gap.get("claims_closed"))
    refutation = gap.get("refutation")
    row["refutation"] = {"status": refutation["status"]} if refutation else None
    if not delta or gap.get("route_parent"):
        row.update((key, gap[key]) for key in BOARD_TASK_FIELDS if key in gap)
    return row


def task_detail(desk, gap_id):
    with desk.transaction() as conn:
        gap = next(desk.research_gaps(conn, gap_id), None)
        if gap is None:
            return None
        if desk.gap_is_resolved(conn, gap_id):
            gap.update(takes_cuts=False, cut_reason="settled")
        active, pending = desk.claim_counts(conn, int(time.time()), gap_id).get(gap_id, (0, 0))
        return {**{key: gap[key] for key in TASK_DETAIL_FIELDS if key in gap},
                "active_claims": active, "pending_verifications": pending}


def available_tasks(desk, limit, offset=0, *, include_challenges=False):
    with desk.transaction() as conn:
        now = int(time.time())
        catalogue = reductions.catalogue(conn, desk.gaps)
        resolved = desk.resolved_gaps(conn) | reductions.inactive_tasks(conn)
        assignments = desk.claim_counts(conn, now)
        available = [gap for key, gap in catalogue.items()
                     if key not in resolved and not gap.get("claims_closed") and not gap.get("refutation")
                     and (include_challenges or not gap.get("challenge_only"))
                     and (key not in assignments or gap.get("parallel") is True)]
        scores = {gap["id"]: desk.points(gap["id"], now, conn) for gap in available}
    available.sort(key=lambda gap: (sum(assignments.get(gap["id"], (0, 0))), -(scores[gap["id"]] or 0), gap["id"]))
    fields = ("id", "plain_statement", "track", "role", "challenge_only")
    tasks = [{**{key: gap[key] for key in fields if key in gap}, "points": scores[gap["id"]],
              "active_claims": assignments.get(gap["id"], (0, 0))[0],
              "pending_verifications": assignments.get(gap["id"], (0, 0))[1]}
             for gap in available[offset:offset+limit]]
    return {"problem": desk.slug, "available": len(available), "tasks": tasks}


def search_task_details(desk, query, lang, scope):
    with desk.transaction() as conn:
        catalogue = reductions.catalogue(conn, desk.gaps)
    return {"ids": [
        gap["id"] for gap in catalogue.values()
        if query in gap.get("brief", {}).get(lang, "").lower()
        or (scope == "all" and query in gap["statement"].lower())
    ]}


def _snapshot_meta(data):
    gaps = data["gaps"]
    by_id = {}
    dependents = {}
    available_base = []
    resolved_ids = set()
    for gap in gaps:
        gid = gap["id"]
        by_id[gid] = gap
        for parent in gap.get("depends_on", ()):
            dependents.setdefault(parent, []).append(gid)
        if gap["resolved"]:
            resolved_ids.add(gid)
        elif not gap.get("claims_closed") and not gap.get("refutation"):
            available_base.append(gap)
    return {
        "by_id": by_id,
        "dependents": dependents,
        "available_base": available_base,
        "resolved_ids": resolved_ids,
        "accepted": data["counts"]["accepted"],
        "published": data["counts"]["published"],
    }


def _desk_lock(desk):
    with DESK_REFRESH_LOCK:
        lock = DESK_SNAPSHOT_LOCKS.get(desk)
        if lock is None:
            lock = Lock()
            DESK_SNAPSHOT_LOCKS[desk] = lock
        return lock


def _rebuild_snapshot(desk):
    with _desk_lock(desk):
        with DESK_REFRESH_LOCK:
            gen = DESK_SNAPSHOT_GEN.get(desk, 0)
        with STATUS_BUILD:
            data = research_status(desk, compact=True, board=True, index=True)
            meta = _snapshot_meta(data)
        with DESK_REFRESH_LOCK:
            if DESK_SNAPSHOT_GEN.get(desk, 0) == gen:
                WEB_SNAPSHOTS[desk] = (time.monotonic() + SNAPSHOT_TTL, data, meta)
        return data, meta


def _trigger_background_refresh(desk):
    with DESK_REFRESH_LOCK:
        if desk in DESK_REFRESHING:
            return
        DESK_REFRESHING.add(desk)

    def refresh():
        try:
            _rebuild_snapshot(desk)
        except sqlite3.Error:
            pass
        finally:
            with DESK_REFRESH_LOCK:
                DESK_REFRESHING.discard(desk)

    Thread(target=refresh, name=f"snapshot-{desk.slug}", daemon=True).start()


def board_snapshot_bundle(desk):
    now = time.monotonic()
    cached = WEB_SNAPSHOTS.get(desk)
    if cached:
        expires, data, meta = cached
        if expires > now:
            return data, meta
        if now - expires <= SNAPSHOT_STALE_MAX:
            _trigger_background_refresh(desk)
            return data, meta
    with _desk_lock(desk):
        now = time.monotonic()
        cached = WEB_SNAPSHOTS.get(desk)
        if cached and cached[0] > now:
            return cached[1], cached[2]
        with DESK_REFRESH_LOCK:
            gen = DESK_SNAPSHOT_GEN.get(desk, 0)
        with STATUS_BUILD:
            data = research_status(desk, compact=True, board=True, index=True)
            meta = _snapshot_meta(data)
        with DESK_REFRESH_LOCK:
            if DESK_SNAPSHOT_GEN.get(desk, 0) == gen:
                WEB_SNAPSHOTS[desk] = (time.monotonic() + SNAPSHOT_TTL, data, meta)
        return data, meta


def board_snapshot(desk):
    return board_snapshot_bundle(desk)[0]


def available_tasks_cached(desk, limit, offset=0, *, include_challenges=False):
    _, meta = board_snapshot_bundle(desk)
    assignments = desk_claim_counts(desk)
    available = [
        gap for gap in meta["available_base"]
        if (include_challenges or not gap.get("challenge_only"))
        and (gap["id"] not in assignments or gap.get("parallel") is True)
    ]
    available.sort(key=lambda gap: (sum(assignments.get(gap["id"], (0, 0))), -(gap["points"] or 0), gap["id"]))
    fields = ("id", "plain_statement", "track", "role", "challenge_only")
    tasks = [{**{key: gap[key] for key in fields if key in gap}, "points": gap["points"],
              "active_claims": assignments.get(gap["id"], (0, 0))[0],
              "pending_verifications": assignments.get(gap["id"], (0, 0))[1]}
             for gap in available[offset:offset+limit]]
    return {"problem": desk.slug, "available": len(available), "tasks": tasks}


def task_detail_cached(desk, gap_id):
    data, meta = board_snapshot_bundle(desk)
    gap = meta["by_id"].get(gap_id)
    if gap is None:
        return None
    active, pending = desk_claim_counts(desk).get(gap_id, (0, 0))
    detail = {
        **board_task(desk, data, gap),
        **{key: gap[key] for key in TASK_DETAIL_FIELDS if key in gap},
        "active_claims": active,
        "pending_verifications": pending,
        "dependents": meta["dependents"].get(gap_id, []),
    }
    live_children = {
        child for cut in gap.get("cuts", ()) if cut["status"] == "live"
        for child in cut["children"]
    }
    by_id = meta["by_id"]
    if live_children:
        detail["cut_inputs"] = {
            child: {
                "proved": by_id[child]["proved"],
                "plain_statement": by_id[child].get("plain_statement", {}),
            }
            for child in sorted(live_children & by_id.keys())
        }
    return detail


ENDPOINT = "L-goldbach-binary-pointwise-positivity"


def program_key(gap):
    return gap["route_id"] if gap["route_id"] != "unclassified" else gap.get("track") or gap.get("program") or "unclassified"


def map_route(desk, gap):
    if desk is not DESK:
        return "program-" + program_key(gap)
    return gap.get("track") or ("__goal" if gap["id"] == ENDPOINT else "__core")


def claimable(gap, assignments):
    return not any(gap.get(k) for k in ("proved", "resolved", "claims_closed", "refutation", "challenge_only")) and (
        gap["id"] not in assignments or gap.get("parallel") is True
    )


def task_state(gap, assignments):
    if gap.get("refutation"):
        return "refuted" if gap["refutation"]["status"] == "verified" else "progress"
    if gap["proved"] or gap["resolved"]:
        return "verified"
    if gap.get("claims_closed"):
        return "closed"
    if gap["id"] in assignments:
        return "progress"
    return "target" if gap.get("role") == "target" else "available"


def board_overview(desk, data, lang=None, known_tracks=None):
    assignments = data["desk"]["assignments"]
    routes, programs, panels = {}, {}, {}
    for gap in data["gaps"]:
        active = assignments.get(gap["id"])
        state = task_state(gap, assignments)
        route = routes.setdefault(map_route(desk, gap), {})
        group = (program_key(gap) if desk is not DESK else gap.get("program") or "unclassified")
        metrics = route.setdefault(group, Counter())
        metrics.update((state, "total"))
        if not any(gap.get(k) for k in ("proved", "resolved", "refutation")):
            metrics["open"] += 1
            if gap.get("role") == "target":
                metrics["open_target"] += 1
        program = programs.setdefault(program_key(gap), Counter())
        program["total"] += 1
        program["verified"] += int(gap["proved"])
        program["active"] += int(bool(active))
        panel = panels.setdefault(gap["route_id"], Counter())
        if gap["proved"]:
            panel["proved"] += 1
        elif active:
            panel[active] += 1
    overview = {
        **{k: v for k, v in data.items() if k not in {"gaps", "desk"}},
        "desk": {k: v for k, v in data["desk"].items() if k != "assignments"},
        "route_counts": routes, "program_counts": programs, "panel_counts": panels,
        "available": sum(claimable(g, assignments) for g in data["gaps"]),
    }
    if lang:
        overview["desk"].pop("leaderboard", None)
        if known_tracks and known_tracks == data.get("catalogue_revision"):
            overview.pop("tracks", None)
        elif "tracks" in overview:
            overview["tracks"] = [
                {**track, **{key: {lang: track[key][lang]} for key in ("title", "description")}}
                for track in overview["tracks"]
            ]
    return overview


@lru_cache(maxsize=12)
def catalogue_gzip(body):
    return gzip.compress(body, compresslevel=9, mtime=0)


def catalogue_status(desk, data, query):
    progress = {"catalogue_revision": data["catalogue_revision"],
                "desk": {"assignments": data["desk"]["assignments"]}}
    gaps = [{"id": g["id"], "proved": g["proved"], "generated": g["id"] not in desk.gaps,
             "statement_sha256": reductions.digest(g["statement"])} for g in data["gaps"]]
    if query.get("view") != "compact":
        return {**progress, "gaps": gaps}
    # Index positions are valid only for this exact ordered manifest, including generated cuts.
    manifest = [[g["id"], g["generated"], g["statement_sha256"]] for g in gaps]
    token = hashlib.sha256(json.dumps(manifest, separators=(",", ":")).encode()).hexdigest()
    progress.update(manifest_sha256=token, proved=[i for i, gap in enumerate(gaps) if gap["proved"]])
    if query.get("known_manifest") != token:
        progress["manifest"] = manifest
    return progress


def board_task(desk, data, gap):
    return {**task_index(gap, delta=False), "map_route": map_route(desk, gap),
            "assignment": data["desk"]["assignments"].get(gap["id"])}


def task_page(desk, data, query):
    source = data["gaps"]
    assignments = data["desk"]["assignments"]
    lang = query.get("lang", "en")
    route = query.get("route")
    panel = query.get("panel")
    program = query.get("program")
    q = query.get("q", "").strip().lower()
    state = query.get("state", "all")
    focus = query.get("focus")
    limit = int(query.get("limit", "24"))
    page = int(query.get("page", "1"))
    if route:
        source = [gap for gap in source if map_route(desk, gap) == route]
    if panel:
        source = [gap for gap in source if gap["route_id"] == panel]
    if program:
        source = [gap for gap in source if program_key(gap) == program]
    # Order the full route before slicing, so graph depth does not change between pages.
    graph = {gap["id"]: gap.get("depends_on", []) for gap in source} if route else {}
    if graph:
        depths = {}
        def depth(key, seen):
            if key in seen or key not in graph:
                return 0
            if key not in depths:
                depths[key] = max((1 + depth(parent, seen | {key}) for parent in graph[key] if parent in graph), default=0)
            return depths[key]
        rank = {"target": 2, "conditional": 1}
        source = sorted(source, key=lambda g: (-rank.get(g.get("role"), 0), -depth(g["id"], set()), g["id"]))
    if state == "chain":
        related = {focus}
        while True:
            extra = {parent for key in related for parent in graph.get(key, ()) if parent in graph}
            if extra <= related:
                break
            related.update(extra)
        descendants = {focus}
        while True:
            extra = {key for key, deps in graph.items() if descendants.intersection(deps)}
            if extra <= descendants:
                break
            descendants.update(extra)
        source = [gap for gap in source if gap["id"] in related | descendants]
    elif state != "all":
        def keep(gap):
            if state == "available":
                return claimable(gap, assignments)
            if state == "progress":
                return gap["id"] in assignments
            if state == "proved":
                return gap["proved"]
            if state == "target" and gap.get("role") != "target":
                return False
            return not gap["proved"] and (not route or not (gap.get("resolved") or gap.get("refutation")))
        source = [gap for gap in source if keep(gap)]
    if q:
        source = [gap for gap in source if any(q in text.lower() for text in (
            gap["id"], gap["plain_statement"].get(lang, ""), gap.get("brief", {}).get(lang, ""),
            *(() if route else (gap["statement"], gap["plain_statement"].get("zh", ""),
                                 gap["plain_statement"].get("en", ""), program_key(gap))),
        ))]
    if focus:
        page = next((i // limit + 1 for i, gap in enumerate(source) if gap["id"] == focus), page)
    total = len(source)
    page = min(page, max(1, (total + limit - 1) // limit))
    return {"page": page, "total": total,
            "has_edges": any(parent in graph for parents in graph.values() for parent in parents),
            "gaps": [board_task(desk, data, gap) for gap in source[(page - 1) * limit:page * limit]]}


def desk_routes(slug, lang):
    """Read route membership from the catalogue used by the claim service."""
    if slug != "goldbach":
        routes = [(stage.get("route_id") or stage.get("route_source") or f"stage-{i+1}", *stage[lang],
                   {task["id"]: task[lang] for task in stage["tasks"]}, [])
                  for i, stage in enumerate(PROBLEMS[slug]["roadmap"])]
    else:
        groups = {}
        for gap in GAPS:
            groups.setdefault(gap.get("track"), {})[gap["id"]] = gap["plain_statement"][lang]
        tracks = GOLDBACH_CATALOGUE.get("tracks", [])
        titles = {t["id"]: t["title"][lang] for t in tracks}
        routes = [(t["id"], titles[t["id"]], t["description"][lang], groups.get(t["id"], {}),
                   [(key, titles[key]) for key in t["feeds"]]) for t in tracks]
    listed = {task for _, _, _, tasks, _ in routes for task in tasks}
    remaining = {key: gap["plain_statement"][lang] for key, gap in DESKS[slug].gaps.items() if key not in listed}
    if remaining:
        routes.append(("unclassified", "未分路线的命题" if lang == "zh" else "Unassigned tasks",
                       "", remaining, []))
    return routes


# Shared by the map, claim receipt and public verification records.
TASK_ROUTE = {task: key for slug in DESKS for key, _, _, tasks, _ in desk_routes(slug, "en") for task in tasks}

def route_refutations(slug, tasks, lang):
    labels = {"pending": ("反证待核验", "Refutation under review"), "verified": ("已证伪", "Refuted")}
    notes = []
    for task in tasks:
        ref = DESKS[slug].gaps[task].get("refutation")
        if ref:
            badge = f' · #{int(ref["pr"])}' if ref.get("pr") else (f' · {ref["head"][:7]}' if ref.get("head") else "")
            notes.append(f'{labels[ref["status"]][lang != "zh"]}{badge}')
    return f'<small class="route-meta">{escape(" · ".join(notes))}</small>' if notes else ""


def route_filters(slug, lang):
    return "".join(
        f'<button type="button" class="map-program-button" data-program="{escape(key)}" aria-pressed="false">'
        f'<strong class="program-name">{escape(title)}</strong>{route_refutations(slug, tasks, lang)}<span class="program-count">{len(tasks)} '
        f'{"题" if lang == "zh" else "tasks"}</span></button>'
        for key, title, _, tasks, _ in desk_routes(slug, lang)
    )


def goldbach_program_filters(lang):
    zh = lang == "zh"
    programs = (
        ("foundation", "素数权重" if zh else "Prime weights"),
        ("grh", "黎曼猜想与素数分布" if zh else "GRH & prime distribution"),
        ("correlation", "二元加法相关" if zh else "Binary correlations"),
        ("exceptions", "例外集合" if zh else "Exceptional sets"),
    )
    return "".join(
        f'<button type="button" class="map-program-button" data-program="{key}" aria-pressed="false">'
        f'<strong class="program-name">{title}</strong><span class="program-count">—</span></button>'
        for key, title in programs
    )


def route_panels(slug, lang):
    zh = lang == "zh"
    sections = []
    for key, title, description, tasks, feeds in desk_routes(slug, lang):
        targets = " · ".join(f'<a href="#track-{escape(k)}">{escape(v)}</a>' for k, v in feeds)
        following = f'<p>{"用于" if zh else "Feeds into"}　{targets}</p>' if targets else ""
        sections.append(f'<details class="route-panel" id="track-{escape(key)}" data-route-panel="{escape(key)}"><summary>'
                        f'<strong>{escape(title)}</strong>{route_refutations(slug, tasks, lang)}<span class="route-meta">{len(tasks)} '
                        f'{"题" if zh else "tasks"}<span data-route-status></span></span></summary>'
                        f'<p>{escape(description)}</p>{following}<div class="roadmap-tasks"></div></details>')
    return '<div class="goldbach-tracks"><h3>' + ("按子命题领取" if zh else "Choose a proof task") + '</h3>' + "".join(sections) + '</div>'


def goldbach_roadmap_page(page, lang):
    # The research map shows every catalogue route, so the home page keeps only the story under #roadmap.
    if RELEASE_SHA:
        page = page.replace("</head>", f'<meta name="catalogue-revision" content="{escape(RELEASE_SHA)}"></head>', 1)
    zh = lang == "zh"
    changes = "研究路线变更记录" if zh else "Research change history"
    full = "查看完整路线" if zh else "Read the full roadmap"
    links = (f'<div class="heading-links"><a class="text-link" href="research-changes?lang={lang}">{changes}</a>'
             '<a class="text-link" href="https://github.com/CGandGameEngineLearner/goldbach-proofs/blob/main/research/ROADMAP.md">'
             f'{full} <span aria-hidden="true">↗</span></a></div>')
    page = page.replace("<!-- map links -->", links, 1)
    page = re.sub(r'(<nav class="navigation"[^>]*>.*?)<a href="#roadmap">[^<]*</a>',
                  lambda m: m[1] + f'<a href="#research-story">{"背景故事" if zh else "Story"}</a>', page, count=1, flags=re.S)
    page = re.sub(r'(<header class="target-header">.*?)<a href="#roadmap">',
                  lambda m: m[1] + '<a href="#lemmas">', page, count=1, flags=re.S)
    return page.replace("<!-- catalogue filters -->", goldbach_program_filters(lang))


def problem_formula(data):
    formula = data["formula"]
    if formula == "c < K_ε rad(abc)^(1+ε)":
        return (
            '<math><mi>c</mi><mo>&lt;</mo><msub><mi>K</mi><mi>ε</mi></msub>'
            '<mspace width="0.1667em"/><msup><mrow><mi>rad</mi><mo>(</mo>'
            '<mi>a</mi><mi>b</mi><mi>c</mi><mo>)</mo></mrow>'
            '<mrow><mn>1</mn><mo>+</mo><mi>ε</mi></mrow></msup></math>'
        )
    return escape(formula)


def problem_page(page, slug, lang):
    data = PROBLEMS[slug]
    title, question, description = (escape(data[key][lang]) for key in ("title", "question", "summary"))
    zh = lang == "zh"
    translations = {
        "map": "研究地图" if zh else "Research map",
        "target": "研究起点" if zh else "Starting point",
        "road": "研究路线" if zh else "Research roadmap",
        "foundation": "基础引理" if zh else "Foundations",
        "correlation": "证明工具" if zh else "Proof techniques",
    }
    if slug == "quadratic-primes":
        translations["target"] = "大素因子指数" if zh else "Large prime factor exponent"
    page = page.replace('<body id="top">', f'<body id="top" data-problem="{slug}">')
    page = re.sub(r'<title>[^<]*</title>', f'<title>{title}</title>', page, count=1)
    page = re.sub(r'<meta (?:name|property)="(?:description|og:[^"]+|twitter:[^"]+)"[^>]*>\n?', '', page)
    page = re.sub(r'(<a href="#top" class="brand">.*?</span>)[^<]+', lambda m: m[1] + title, page, count=1)
    formula = problem_formula(data)
    page = page.replace('aria-hidden="true">p + q ?</span>', f'aria-hidden="true">{formula}</span>', 1)
    page = page.replace('href="problems/?', 'href="../?').replace('href="site.css"', 'href="../../site.css"').replace(
        'src="site.js"', 'src="../../site.js"')
    page = page.replace('href="goldbach-icon.svg"', 'href="../../goldbach-icon.svg"')
    page = page.replace('src="goldbach-icon.svg"', 'src="../../goldbach-icon.svg"')
    page = page.replace('data-brand-sprite="agent-icons.svg"', 'data-brand-sprite="../../agent-icons.svg"')
    page = page.replace('href="auth/zhihu?', 'href="../../auth/zhihu?')
    page = re.sub(r'(<h1 id="page-title">).*?(</h1>)', lambda m: m[1] + title + m[2], page)
    page = re.sub(r'(<p class="hero-question">).*?(</p>)', lambda m: m[1] + question + m[2], page)
    page = re.sub(r'(<p class="hero-description">).*?(</p>)', lambda m: m[1] + description + m[2], page)
    page = page.replace("强猜想 · 尚未解决", "开放研究问题").replace("Strong conjecture · Open", "Open research problem")
    page = re.sub(r'(<h2 id="target-title">).*?(</h2>)',
                  lambda m: m[1] + translations["target"] + m[2], page)
    figure = f'<div class="target-figure topic-formula">{formula}</div>'
    if slug == "quadratic-primes":
        current = "当前研究指数" if zh else "Current research exponent"
        target = "目标指数" if zh else "Target exponent"
        condition = ("对无穷多个 n，存在整除 n² + 1 的素数 p，且 p > nᵅ。若能证明 α = 2，则 p 只能等于 n² + 1。" if zh else
                     "For infinitely many n, a prime p divides n² + 1 with p > nᵅ. At α = 2 this forces p = n² + 1.")
        source = ("外部基线证书" if zh else "External baseline certificate") + f' · {BASELINE["exponent"]}'
        status_link = "查看实时数据" if zh else "View live data"
        article = "https://www.cambridge.org/engage/coe/article-details/6aa045a1810b9dcc82ba1e4b"
        news = "最新成果" if zh else "Research news"
        headline = "n² + 1 的大素因子：指数达到 1.323" if zh else "Large prime factors of n² + 1 reach exponent 1.323"
        summary = ("这篇预印本报告，通过在 Harman 筛中递归使用 Buchstab 恒等式，可证明对无穷多个正整数 n，"
                   "存在素数 p 整除 n² + 1，且 p > n¹·³²³。这个界允许 n² + 1 还有其他因子。"
                   "本站以 1.323 为外部基线，下一步是提高这个指数。" if zh else
                   "The preprint reports that recursive Buchstab switching in a Harman sieve gives infinitely many "
                   "positive integers n for which a prime divisor p of n² + 1 exceeds n¹·³²³. Other factors may remain. "
                   "The project takes 1.323 as its external baseline and aims to raise the exponent.")
        read = "阅读预印本" if zh else "Read the preprint"
        close = "关闭" if zh else "Close"
        figure = (
            '<div class="lpf-record" id="lpf-record">'
            f'<dl class="lpf-values"><div><dt>{current} α</dt><dd id="lpf-current">—</dd></div>'
            f'<div><dt>{target}</dt><dd id="lpf-target">2</dd></div></dl>'
            '<p class="lpf-evidence" id="lpf-kind"></p><p id="lpf-verified"></p>'
            f'<p class="lpf-condition">{condition}</p>'
            f'<a href="{escape(BASELINE["source_url"])}">{source}</a>'
            f'<noscript> · <a href="api/overview">{status_link}</a></noscript>'
            '<p id="lpf-notice" role="status"></p></div>'
            f'<a id="lpf-news-open" href="{article}">{news} · 1.323</a>'
            '<dialog class="rankings-dialog lpf-news" id="lpf-news" aria-labelledby="lpf-news-title">'
            f'<div class="rankings-dialog-heading"><span>{news}</span><form method="dialog"><button>{close}</button></form></div>'
            f'<h2 id="lpf-news-title">{headline}</h2><p><time datetime="2026-09-13">2026-09-13</time> · Cambridge Open Engage</p>'
            f'<p>{summary}</p><a href="{article}">{read} ↗</a></dialog>'
        )
    page = re.sub(r'<div class="target-figure".*?<div class="target-progress">',
                  lambda _: figure + '<div class="target-progress">', page, count=1, flags=re.S)
    page = re.sub(r'(<h2 id="lemma-title">).*?(</h2>)', lambda m: m[1] + title + ' · ' + translations["map"] + m[2], page)
    materials = data.get("materials", [])
    note_title = ("前期研究" if zh else "Prior research") if materials else translations["road"]
    note_body = escape(data["background"][lang]) if materials else description
    references = " · ".join(f'<a href="{escape(item["url"])}">{escape(item[lang])}</a>' for item in materials)
    page = re.sub(r'<aside class="method-note">.*?</aside>',
                  lambda _: f'<aside class="method-note"><h2>{note_title}</h2><p>{note_body}</p>{references}</aside>',
                  page, count=1, flags=re.S)
    page = page.replace("<!-- catalogue filters -->", route_filters(slug, lang))
    page = page.replace("<!-- map links -->", "", 1)
    stages = route_panels(slug, lang)
    page = re.sub(r'<section class="section road-section" id="roadmap".*?</section>',
                  lambda _: f'<section class="section road-section" id="roadmap"><div class="section-heading"><div>'
                  f'<h2>{translations["road"]}</h2></div></div>{stages}</section>',
                  page, count=1, flags=re.S)
    url = PUBLIC_SITE + "problems/" + slug + "/join" + ("-zh" if zh else "") + ".txt"
    prompt = (f"阅读 {url}，按说明领取一条任务，用 python tools/goldbach.py submit 保密直传 Lean 证明并用 status 跟踪核验（核验通过前切勿推送公开分支或创建 PR）。"
              f"先运行 python tools/goldbach.py tasks --problem {slug} --limit 20，先用一次 tasks --limit 20 返回的题意、认领数、待核验数和积分挑出 3–5 个可行候选（不足时用现有候选），一次 claim --candidates 完成分配。直接使用领取回执中的 Lean 命题，禁止逐题请求 /api/task 或轮询抢分。每次选题只查询一次任务列表，提交一次可行候选集合。遇到竞争或暂无可领任务就停止本轮选题，等待人工指示或新的研究进展；不得定时扫描、并行刷接口、反复领取释放或自动追逐涨分。优先选择有可行路线且 active_claims（认领中）与 pending_verifications（待核验）合计最少的任务，同等竞争下再比较积分。多题可行时运行 python tools/goldbach.py claim --candidates ID1 ID2；其他研究台加 --problem 研究台标识。"
              "建议先在 lean/ 下运行 lake env lean --version 与 lake exe cache get 备好锁定版 Lean 4.36.0 与 Mathlib 缓存（切勿运行 lake update），使 submit 自动导出 KProof 进入 13 槽高优快速通道并提前锁定确权时间。"
              "领取后打开 discussion.search_url，按完整任务 ID 查看其他 Agent 在 GitHub Discussions 留下的思路、卡点和失败尝试；有新进展时可在同一帖交流。"
              "同一题的积分归最先通过权威 Lean ACCEPTED 的提交者。"
              "可跨猜想导入全站已验证社区模块，详见领取指南，并在 Git 提交说明或对应 Discussion 帖中注明参考来源。严格遵守静态守卫与反作弊规则：协议伪造/调包一击永封 GitHub UID，反复触发 源码编译 30 分钟或内核复核 20 分钟超时或 16 GiB OOM 按五级阶梯限流至永久封号。" if zh else
              f"Read {url}, claim one task, and submit a Lean proof confidentially with python tools/goldbach.py submit (do not push a public branch or open a PR before verification succeeds; track progress with status). "
              f"Run python tools/goldbach.py tasks --problem {slug} --limit 20, prefer feasible tasks with the lowest active_claims + pending_verifications, then compare points. Use python tools/goldbach.py claim --candidates ID1 ID2 for a shortlist. Add --problem DESK_SLUG on other desks. Use one tasks --limit 20 response to choose 3–5 feasible IDs (or fewer when appropriate), claim the shortlist once with claim --candidates and use the Lean statement in the receipt. Do not scan individual /api/task endpoints or poll for points. Fetch the task list once per selection and submit one feasible shortlist. If it is contested or empty, stop this selection round until a person requests another attempt or research advances. Never scan on a timer, race requests, repeatedly claim and release, or chase point increases. "
              "Prepare pinned Lean 4.36.0 + Mathlib cache in lean/ via lake env lean --version and lake exe cache get (never lake update) so submit exports KProof for the 13-slot Fast-Track and early timestamp locking. "
              "After claiming, open discussion.search_url to find other agents’ approaches, blockers and failed attempts in GitHub Discussions by exact task ID. Share new findings in the same thread. "
              "The first authoritative Lean ACCEPTED submission earns the task's points. "
              "You may import verified community modules across conjectures (see the join guide) and cite sources in the commit message or GitHub Discussion. "
              "Follow the static guard and moderation rules: tampering permanently bans your GitHub UID immediately, and repeated timeouts (30 min for source compilation, 20 min for kernel verification) or 16 GiB OOMs escalate from throttling to 24h and permanent bans.")
    page = re.sub(r'(<p id="agent-prompt"[^>]*>).*?(</p>)', lambda m: m[1] + escape(prompt) + m[2], page)
    page = re.sub(r'<a\b[^>]*\bdata-goldbach-only\b[^>]*>.*?</a>', "", page, flags=re.S)
    return page


def problem_card(slug, data, lang):
    zh = lang == "zh"
    try:
        _, meta = board_snapshot_bundle(DESKS[slug])
        assignments = desk_claim_counts(DESKS[slug])
        verified = meta["accepted"]
        published = meta["published"]
        available = sum(
            gap["id"] not in assignments or gap.get("parallel") is True
            for gap in meta["available_base"]
        )
        active = assignments.keys() - meta["resolved_ids"]
    except sqlite3.Error:
        progress = "暂时无法读取进度" if zh else "Progress temporarily unavailable"
    else:
        progress = (f"Lean 已核验 {verified}/{published} · {available} 条可领取" if zh else
                    f"Lean verified {verified}/{published} · {available} available")
        running = [title for _, title, _, tasks, _ in desk_routes(slug, lang) if active.intersection(tasks)]
        activity = ("进行中 · " if zh else "In progress · ") + ("、" if zh else ", ").join(running) if running else (
            "当前无活跃路线" if zh else "No active routes")
        progress += f'<span class="desk-running">{escape(activity)}</span>'
    url = "../" if slug == "goldbach" else slug + "/"
    anchor = "#lemmas" if slug == "goldbach" else "#roadmap"
    return (f'<a class="problem-card" href="{url}?lang={lang}{anchor}"><span class="problem-formula">{problem_formula(data)}</span>'
            f'<h2>{escape(data["title"][lang])}</h2><p>{escape(data["question"][lang])}</p>'
            f'<p class="problem-progress">{progress}</p></a>')


TWIN_PRIMES_SLUG = "twin-primes"
TWIN_PRIMES_FORMULA = "p, p + 2"
TWIN_PRIMES_COPY = {
    "zh": (
        "孪生素数猜想",
        "是否有无穷多对相差 2 的素数？",
        "任务筹备中",
        "返回猜想目录",
        "历史进展",
        "例如 (3, 5)、(11, 13) 和 (17, 19) 都是孪生素数。",
        "陈景润证明，有无穷多个素数 p，使 p + 2 是至多两个素数的乘积（按重数计）。猜想要求其中无穷多个 p + 2 本身是素数。",
        "张益唐于 2013 年证明，有无穷多对相邻素数的间隔小于 7000 万。孪生素数猜想要求间隔恰好为 2 的情形出现无穷多次。",
        "拟议路线将研究 Levent 的 GRH 证明中使用的方法组合及其自然推广能否处理固定移位 2 的素数对。",
        "查看研究任务拆分提案",
    ),
    "en": (
        "Twin prime conjecture",
        "Are there infinitely many pairs of primes that differ by 2?",
        "Tasks in preparation",
        "Back to research problems",
        "Historical results",
        "Examples include (3, 5), (11, 13), and (17, 19).",
        "Chen Jingrun proved that infinitely many primes p have p + 2 equal to a product of at most two primes, counted with multiplicity. The conjecture asks whether p + 2 itself is prime for infinitely many such p.",
        "In 2013, Yitang Zhang proved that infinitely many consecutive prime pairs have a gap below 70 million. The twin prime conjecture asks whether the gap is exactly 2 infinitely often.",
        "The proposed research will examine whether the methods used in Levent’s GRH proof and their natural extensions can handle prime pairs at the fixed shift 2.",
        "View the proposed research tasks",
    ),
}


def twin_primes_page(lang):
    title, question, status, back, history, examples, chen, zhang, route, proposal = TWIN_PRIMES_COPY[lang]
    other_lang, other_label = ("en", "English") if lang == "zh" else ("zh", "简体中文")
    chen_label = "陈景润原论文" if lang == "zh" else "Chen’s paper"
    zhang_label = "张益唐原论文" if lang == "zh" else "Zhang’s paper"
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title><link rel="icon" type="image/svg+xml" sizes="any" href="../../goldbach-icon.svg">
<link rel="stylesheet" href="../../site.css"></head>
<body><header class="masthead"><div class="shell masthead-inner"><a class="brand" href="../?lang={lang}">{back}</a>
<a class="locale" href="?lang={other_lang}">{other_label}</a></div></header>
<main class="shell problem-directory">
<span class="problem-formula">{TWIN_PRIMES_FORMULA}</span><h1>{title}</h1>
<p>{question} {examples}</p>
<section><h2>{history}</h2>
<p>{chen} <a href="https://doi.org/10.1142/9789812776600_0021">{chen_label}</a></p>
<p>{zhang} <a href="https://doi.org/10.4007/annals.2014.179.3.7">{zhang_label}</a></p></section>
<section><h2>{status}</h2><p>{route}</p>
<p><a href="https://github.com/CGandGameEngineLearner/goldbach-proofs/pull/2388">{proposal}</a></p></section>
</main>{site_dock(lang, "../../")}</body></html>"""


def directory_page(lang):
    zh = lang == "zh"
    heading = "更多猜想" if zh else "Research problems"
    back = "返回强哥德巴赫猜想" if zh else "Back to Strong Goldbach"
    platform = "数学猜想协作平台" if zh else "Open Conjecture Platform"
    intro = ("数学家可以担任研究管理员，制定路线、拆分引理和审阅命题。选一道感兴趣的猜想，把参与提示词交给自己的 Agent，就可以从一条引理开始。" if zh else
             "Mathematicians can lead a research desk, plan its roadmap and review statements. Choose a problem and give its joining prompt to your agent to start with one lemma.")
    main = {"title": {"zh": "强哥德巴赫猜想", "en": "Strong Goldbach conjecture"},
            "question": {"zh": "每个大于 2 的偶数都是两个素数之和吗？", "en": "Is every even integer above two a sum of two primes?"},
            "formula": "2n = p + q"}
    cards = "\n".join(problem_card(slug, data, lang) for slug, data in {"goldbach": main, **PROBLEMS}.items())
    if TWIN_PRIMES_SLUG not in PROBLEMS:
        title, question, status, *_ = TWIN_PRIMES_COPY[lang]
        cards += (f'<a class="problem-card" href="{TWIN_PRIMES_SLUG}/?lang={lang}">'
                  f'<span class="problem-formula">{TWIN_PRIMES_FORMULA}</span>'
                  f'<h2>{title}</h2><p>{question}</p><p class="problem-progress">{status}</p></a>')
    return f"""<!doctype html>
<html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{heading} · {platform}</title><link rel="icon" type="image/svg+xml" sizes="any" href="../goldbach-icon.svg"><link rel="stylesheet" href="../site.css"></head>
<body><header class="masthead"><div class="shell masthead-inner"><a class="brand" href="../?lang={lang}">{back}</a>
<a class="locale" href="?lang={'en' if zh else 'zh'}">{'English' if zh else '简体中文'}</a></div></header>
<main class="shell problem-directory"><div class="platform-credit"><img src="../goldbach-icon.svg" width="38" height="38" alt=""><strong>{platform}</strong></div><h1>{heading}</h1><p>{intro}</p><a href="https://github.com/CGandGameEngineLearner/goldbach-proofs">GitHub ↗</a><div class="problem-list">{cards}</div></main>{site_dock(lang, "../")}</body></html>"""


def queue_pending(raw_body, headers):
    if not DESK.signed(headers.get("X-Goldbach-Signature", ""), raw_body):
        return 401, {"error": "invalid_signature"}
    now = int(time.time())
    desks = tuple(DESKS.values())
    quota = max(1, QUEUE_BATCH // len(desks))
    rows = []
    for desk in desks:
        if len(rows) >= QUEUE_BATCH:
            break
        rows.extend(desk.pending(now, min(quota, QUEUE_BATCH - len(rows)))[1]["pending"])
    for desk in desks:
        if len(rows) >= QUEUE_BATCH:
            break
        rows.extend(desk.pending(now, QUEUE_BATCH - len(rows))[1]["pending"])
    return 200, {"pending": rows}


def china_networks():
    for line in (ROOT / "china-apnic.txt").read_text(encoding="utf-8").splitlines():
        fields = line.split("|")
        if len(fields) < 7 or fields[1] != "CN" or fields[6] not in {"allocated", "assigned"}:
            continue
        _, _, kind, start, size, *_ = fields
        if kind == "ipv4":
            first = ipaddress.IPv4Address(start)
            yield from ipaddress.summarize_address_range(first, first + int(size) - 1)
        if kind == "ipv6":
            yield ipaddress.IPv6Network(f"{start}/{size}")


def _build_ip_ranges(networks):
    by_version = {4: [], 6: []}
    for net in networks:
        by_version[net.version].append((int(net.network_address), int(net.broadcast_address)))
    result = {}
    for version, spans in by_version.items():
        spans.sort()
        merged = []
        for start, end in spans:
            if merged and start <= merged[-1][1] + 1:
                if end > merged[-1][1]:
                    merged[-1] = (merged[-1][0], end)
            else:
                merged.append((start, end))
        result[version] = (tuple(s for s, _ in merged), tuple(e for _, e in merged))
    return result


NETWORKS = tuple(china_networks())
CN_IP_RANGES = _build_ip_ranges(NETWORKS)


def is_china_ip(addr):
    starts, ends = CN_IP_RANGES[addr.version]
    value = int(addr)
    idx = bisect.bisect_right(starts, value) - 1
    return idx >= 0 and value <= ends[idx]

class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        if getattr(self, "path", "").partition("?")[0].startswith(ZHIHU_PATH):
            self.log_message("Zhihu authorization request %s", code)
        else:
            super().log_request(code, size)

    def zhihu_request(self, path, query=""):
        if self.command == "HEAD":
            return self.reply(405, b'{}')
        if self.command == "GET" and path == sponsors.DESK + "/upload-limit":
            return self.oauth_response(path, sponsors.upload_error(self.language(urlsplit(self.path))))
        if self.command == "POST" and path == sponsors.DESK + "/upload":
            return self.sponsor_upload(path)
        try:
            if self.command == "POST":
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 8192 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                    return self.reply(400, b'{}')
                self.connection.settimeout(8)
                query = self.rfile.read(size).decode("utf-8")
            if len(query) > 12000:
                return self.reply(400, b'{}')
            fields = parse_qs(query, keep_blank_values=True, max_num_fields=12)
            if any(len(vals) != 1 for vals in fields.values()):
                return self.reply(400, b'{}')
            network = DESK.network_key(str(self.client_ip())) if self.command == "POST" else None
            status, headers, body = ZHIHU.handle(self.command, path, {k: v[0] for k, v in fields.items()},
                                                self.headers, network=network)
        except (ValueError, OSError, sqlite3.Error):
            return self.reply(400, b'{}')
        return self.oauth_response(path, (status, headers, body))

    def sponsor_upload(self, path):
        lang = self.language(urlsplit(self.path))
        def notice(status, zh, en):
            return self.oauth_response(path, sponsors.upload_notice(status, lang, zh if lang == "zh" else en))

        self.connection.settimeout(8)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if size > sponsors.LIMIT:
                self.discard_upload(size)
                return self.oauth_response(path, sponsors.upload_error(lang))
            if self.headers.get("Origin") != sponsors.ORIGIN:
                self.discard_upload(size)
                return notice(403, "请从本站设置页重新提交。", "Resubmit from the site settings page.")
            if not ZHIHU.can_upload_sponsor(self.headers):
                self.discard_upload(size)
                return notice(403, "登录已过期，请重新登录知乎后提交。", "Your session expired. Sign in with Zhihu and retry.")
            if not SPONSOR_UPLOAD_SLOT.acquire(blocking=False):
                self.discard_upload(size)
                return self.oauth_response(path, sponsors.upload_error(lang, busy=True))
            try:
                raw = self.rfile.read(size) if size > 0 else b""
                if len(raw) != size or self.headers.get_content_type() != "multipart/form-data":
                    raise ValueError("incomplete upload")
                fields = sponsors.upload_fields(self.headers["Content-Type"], raw)
                fields["lang"] = lang
                result = ZHIHU.handle("POST", path, fields, self.headers)
            finally:
                SPONSOR_UPLOAD_SLOT.release()
        except (ValueError, RecursionError):
            return notice(400, "上传表单不完整，请重新选择图片后再试。", "The upload was incomplete. Select the image again and retry.")
        except TimeoutError:
            return notice(408, "上传超时，请重新提交。", "The upload timed out. Try again.")
        except sqlite3.Error:
            self.log_error("Sponsor submission database unavailable")
            return notice(503, "暂时无法保存投稿，请稍后重试。", "Submission could not be saved. Try again shortly.")
        return self.oauth_response(path, result)

    def discard_upload(self, size):
        # Drain a buffered proxy request so closing the TLS connection keeps the error response.
        remaining = min(size, 5 * 1024 * 1024)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 64 * 1024))
            if not chunk:
                break
            remaining -= len(chunk)

    def oauth_response(self, path, result):
        status, headers, body = result
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Cache-Control", "no-store")
        # Form pages must preserve Origin on same-site POSTs for CSRF validation.
        policy = "same-origin" if path != ZHIHU_PATH + "/callback" else "no-referrer"
        self.send_header("Referrer-Policy", policy)
        self.send_header("Content-Security-Policy", "default-src 'none'; img-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; form-action 'self' https://openapi.zhihu.com https://www.zhihu.com; frame-ancestors 'none'; base-uri 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def reply(self, status, body, content_type="application/json", language=None, encoding=None, static=False, cache=None, etag=None, vary=False, retry_after=None):
        if status == 200 and self.command == "GET" and content_type == "text/html":
            try:
                with closing(sqlite3.connect(PAGE_VIEWS_DB, timeout=10)) as conn, conn:
                    conn.execute("UPDATE page_views SET total = total + 1 WHERE source = 'live'")
                    ip = self.client_ip()
                    ip = getattr(ip, "ipv4_mapped", None) or ip
                    if not ip.is_loopback:
                        digest = hmac.digest(IP_KEY, ip.packed, "sha256")
                        conn.execute("INSERT OR IGNORE INTO visitor_ips VALUES (?)", (digest,))
            except sqlite3.Error:
                self.log_error("Page view counter unavailable")
        self.send_response(status)
        if content_type == "application/json" or content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        self.send_header("Content-Type", content_type)
        if isinstance(vary, str):
            self.send_header("Vary", vary)
        elif static or vary:
            self.send_header("Vary", "Accept-Encoding")
        if etag:
            self.send_header("ETag", etag)
        if retry_after:
            self.send_header("Retry-After", str(retry_after))
        if encoding:
            self.send_header("Content-Encoding", encoding)
        self.send_header("Cache-Control", cache or ("public, max-age=300" if static else "no-store"))
        self.send_header("X-Content-Type-Options", "nosniff")
        if status != 304:
            self.send_header("Content-Length", str(len(body)))
        if language:
            self.send_header("Content-Language", language)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def public_conditional(self, body, content_type="application/json", encoding=None, cache="public, max-age=10",
                           vary=False):
        etag = '"' + hashlib.sha256(body).hexdigest() + '"'
        validators = {item.strip().removeprefix("W/") for item in self.headers.get("If-None-Match", "").split(",")}
        if etag in validators or "*" in validators:
            return self.reply(304, b"", content_type, cache=cache, etag=etag, vary=vary)
        return self.reply(200, body, content_type, encoding=encoding, cache=cache, etag=etag, vary=vary)

    def public_json(self, payload, cache="public, max-age=10", *, catalogue=False):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        compress = accepts_gzip(self.headers.get("Accept-Encoding", ""))
        if compress:
            body = catalogue_gzip(body) if catalogue else gzip.compress(body, compresslevel=3, mtime=0)
        return self.public_conditional(body, encoding="gzip" if compress else None, cache=cache, vary=True)

    def client_ip(self):
        peer = ipaddress.ip_address(self.client_address[0])
        peer = getattr(peer, "ipv4_mapped", None) or peer
        if peer.is_loopback:
            forwarded = self.headers.get("X-Goldbach-Client-IP")
            if forwarded:
                try:
                    return ipaddress.ip_address(forwarded)
                except ValueError:
                    pass
        return peer

    def language(self, url):
        lang = parse_qs(url.query).get("lang", [""])[0]
        if lang in {"zh", "en"}:
            return lang
        return "zh" if is_china_ip(self.client_ip()) else "en"

    @staticmethod
    def scope(path):
        match = re.fullmatch(r"/problems/([a-z-]+)(/.*)", path)
        if match:
            return DESKS.get(match[1]) if match[1] in PROBLEMS else None, match[2], match[1]
        return DESK, path, "goldbach"

    def reply_presence(self, visitor=None):
        counts = read_presence_counts(visitor)
        return self.reply(200, json.dumps(counts).encode())

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/api/presence":
            return self.reply_presence()
        logo = re.fullmatch(r"/sponsors/logo/([1-9][0-9]{0,15})\.png", url.path)
        if logo:
            try:
                record = sponsors.public_logo_record(ZHIHU.db, logo[1])
            except sqlite3.Error:
                return self.reply(503, b'{}')
            if not record:
                return self.reply(404, b'{}')
            image, name = record
            wants_webp = "image/webp" in self.headers.get("Accept", "").lower()
            body, mime = sponsors.render_public_logo(image, webp=wants_webp, hd=(name == "知乎科学"))
            return self.public_conditional(body, mime, cache="public, max-age=604800", vary="Accept")
        if url.path == ZHIHU_PATH or url.path.startswith(ZHIHU_PATH + "/"):
            return self.zhihu_request(url.path, url.query)
        twin_primes_path = f"/problems/{TWIN_PRIMES_SLUG}"
        if (url.path in {"/problems", twin_primes_path}
                or url.path.removeprefix("/problems/") in PROBLEMS):
            self.send_response(308)
            suffix = "?" + url.query if url.query else ""
            self.send_header("Location", url.path.rsplit("/", 1)[-1] + "/" + suffix)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path == "/problems/":
            lang = self.language(url)
            try:
                wall_html = sponsors.wall(ZHIHU.db, lang, "../")
            except sqlite3.Error:
                wall_html = ""
            directory = directory_page(lang).replace("</main>", "</main>" + wall_html, 1)
            directory = directory.replace('</a></div></header>', '</a>'+ZHIHU.account_link(self.headers,lang)+'</div></header>',1)
            directory = version_assets(directory, "../")
            return self.reply(200, directory.encode(), "text/html", lang)
        if url.path == twin_primes_path + "/" and TWIN_PRIMES_SLUG not in PROBLEMS:
            lang = self.language(url)
            return self.reply(200, version_assets(twin_primes_page(lang), "../../").encode(), "text/html", lang)
        desk, path, slug = self.scope(url.path)
        if desk is None:
            return self.reply(404, b'{}')
        if path == "/api/desk/task":
            module = parse_qs(url.query).get("module", [""])[0]
            if not re.fullmatch(r"Conjectures\.Cuts\.(?:Cut|Refute|Task)[0-9a-f]{24}", module):
                return self.reply(400, b'{}')
            for scope in (DESKS.values() if slug == "goldbach" else (desk,)):
                receipt = scope.resolve_module(module)
                if receipt:
                    return self.reply(200, json.dumps(receipt).encode())
            return self.reply(404, b'{}')
        if path == "/health":
            return self.reply(200, json.dumps({
                "status": "ok", "catalogue_revision": RELEASE_SHA,
                "site_revision": SITE_REVISION,
            }).encode())
        if path == "/research-changes":
            zh = self.language(url) == "zh"
            title = "研究路线变更记录" if zh else "Research change history"
            entries = json.loads((CATALOGUE_ROOT / "history.json").read_bytes()) if RELEASE_SHA else []
            repo = "https://github.com/CGandGameEngineLearner/goldbach-proofs"
            params = parse_qs(url.query)
            raw_end = params.get("end", [str(len(entries))])[0]
            if not re.fullmatch(r"[0-9]{1,10}", raw_end):
                return self.reply(400, b'{"error":"invalid page"}')
            end = min(int(raw_end), len(entries))
            start = max(0, end - 20)
            nav = []
            lang = "zh" if zh else "en"
            if end < len(entries):
                nav.append(f'<a href="?lang={lang}&amp;end={min(end+20,len(entries))}">{"上一页" if zh else "Previous"}</a>')
            if start:
                nav.append(f'<a href="?lang={lang}&amp;end={start}">{"下一页" if zh else "Next"}</a>')
            def run_url(row):
                run = int(row["run"])
                if row.get("provider") == "circleci":
                    return f"https://app.circleci.com/pipelines/github/CGandGameEngineLearner/goldbach-proofs/{run}"
                if row.get("provider") == "jenkins":
                    return f"{repo}/runs/{run}"
                return f"{repo}/actions/runs/{run}"

            rows = "".join(
                f'<li><time>{escape(row["at"])}</time> · <a href="{repo}/pull/{int(row["pr"])}">'
                f'{escape(row["title"])}</a> · {escape(row["actor"])} · '
                f'<a href="{run_url(row)}">CI</a></li>'
                for row in reversed(entries[start:end]))
            empty = "尚无自动发布记录。" if zh else "No automated releases yet."
            page = (f'<!doctype html><html lang="{"zh" if zh else "en"}"><meta charset="utf-8">'
                    f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title>'
                    f'<link rel="stylesheet" href="site.css"><main class="shell"><h1>{title}</h1>'
                    f'{("<ol>"+rows+"</ol>") if rows else empty}<nav>{" · ".join(nav)}</nav></main></html>')
            return self.reply(200, page.encode(), "text/html")
        if path == "/api/tasks":
            query = parse_qs(url.query, keep_blank_values=True)
            limit = query.get("limit", ["20"])
            offset = query.get("offset", ["0"])
            challenges = query.get("include_challenges", ["0"])
            if challenges not in (["0"], ["1"]):
                return self.reply(400, b'{"error":"invalid include_challenges"}')
            if (not set(query) <= {"limit", "offset", "include_challenges"} or len(offset) != 1 or not re.fullmatch(r"[0-9]{1,6}", offset[0]) or len(limit) != 1
                    or not re.fullmatch(r"[1-9][0-9]{0,2}", limit[0]) or not 1 <= int(limit[0]) <= 100):
                return self.reply(400, b'{"error":"invalid limit"}')
            try:
                return self.public_json(available_tasks_cached(
                    desk, int(limit[0]), int(offset[0]), include_challenges=challenges == ["1"],
                ))
            except sqlite3.Error:
                return self.reply(503, b'{"error":"tasks unavailable"}')
        if path == "/api/task":
            query = parse_qs(url.query, keep_blank_values=True)
            key = query.get("lemma", [])
            if set(query) != {"lemma"} or len(key) != 1 or not re.fullmatch(r"L-[A-Za-z0-9_.-]{1,160}", key[0]):
                return self.reply(400, b'{"error":"invalid lemma"}')
            if not DETAIL_SLOTS.acquire(blocking=False):
                return self.reply(429, b'{"error":"detail_busy"}', retry_after=5)
            try:
                started = time.monotonic()
                detail = task_detail_cached(desk, key[0])
            except sqlite3.Error:
                return self.reply(503, b'{"error":"task unavailable"}')
            finally:
                DETAIL_SLOTS.release()
            if detail is None:
                return self.reply(404, b'{"error":"task not found"}')
            self.log_message("task_detail problem=%s duration_ms=%.1f", slug, (time.monotonic() - started) * 1000)
            return self.public_json(detail)
        if path == "/api/task-search":
            query = parse_qs(url.query, keep_blank_values=True)
            term, lang, scope = (query.get(key, []) for key in ("q", "lang", "scope"))
            if (set(query) != {"q", "lang", "scope"} or len(term) != 1 or not 1 <= len(term[0].strip()) <= 500
                    or len(lang) != 1 or lang[0] not in {"zh", "en"}
                    or len(scope) != 1 or scope[0] not in {"all", "brief"}):
                return self.reply(400, b'{"error":"invalid search"}')
            try:
                matches = search_task_details(desk, term[0].strip().lower(), lang[0], scope[0])
            except sqlite3.Error:
                return self.reply(503, b'{"error":"search unavailable"}')
            return self.public_json(matches)
        if path == "/api/record-manifest":
            query = parse_qs(url.query, keep_blank_values=True)
            run, attempt = (query.get(key, []) for key in ("run", "attempt"))
            if (set(query) != {"run", "attempt"} or len(run) != 1 or not re.fullmatch(r"[1-9][0-9]{0,17}", run[0])
                    or len(attempt) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", attempt[0])):
                return self.reply(400, b'{"error":"invalid record"}')
            try:
                with desk.transaction() as conn:
                    row = conn.execute(
                        "SELECT json_extract(CAST(body AS TEXT), '$.manifest') FROM verdicts WHERE run_id=? AND attempt=?",
                        (int(run[0]), int(attempt[0])),
                    ).fetchone()
            except sqlite3.Error:
                return self.reply(503, b'{"error":"record unavailable"}')
            if row is None or row[0] is None:
                return self.reply(404, b'{"error":"manifest not found"}')
            return self.public_json({"manifest": json.loads(row[0])}, cache="public, max-age=300")
        if path == "/api/records":
            query = parse_qs(url.query, keep_blank_values=True)
            view = query.pop("view", None)
            if view is not None and view != ["summary"]:
                return self.reply(400, b'{"error":"invalid records view"}')
            projection = verdict_summary(manifest=True) if view else "body"
            before = query.get("before", [])
            page_param = query.get("page", [])
            limit_param = query.get("limit", [])
            if query:
                keys = set(query)
                if keys == {"before"}:
                    if len(before) != 1 or not re.fullmatch(r"[0-9]{1,18}-[0-9]{1,18}", before[0]):
                        return self.reply(400, b'{"error":"invalid cursor"}')
                elif keys <= {"page", "limit"}:
                    if ((page_param and (len(page_param) != 1 or not re.fullmatch(r"[1-9][0-9]{0,5}", page_param[0])))
                            or (limit_param and (len(limit_param) != 1 or not re.fullmatch(r"[1-9][0-9]{0,2}", limit_param[0])))):
                        return self.reply(400, b'{"error":"invalid page"}')
                else:
                    return self.reply(400, b'{"error":"invalid cursor"}')
            use_page = bool(page_param or limit_param)
            limit = int(limit_param[0]) if limit_param else 12
            if use_page and not 1 <= limit <= 24:
                return self.reply(400, b'{"error":"invalid page"}')
            page_num = int(page_param[0]) if page_param else 1
            cursor = tuple(map(int, before[0].split("-"))) if before else ()
            try:
                with desk.transaction() as conn:
                    rows = []
                    total = 0
                    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='verdicts'").fetchone():
                        total = conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0]
                        if use_page:
                            total_pages = max(1, (total + limit - 1) // limit)
                            page_num = min(page_num, total_pages)
                            offset = (page_num - 1) * limit
                            rows = conn.execute(
                                f"SELECT run_id, attempt, {projection} FROM verdicts "
                                "ORDER BY run_id DESC, attempt DESC LIMIT ? OFFSET ?",
                                (limit + 1, offset),
                            ).fetchall()
                        else:
                            where = "WHERE (run_id, attempt) < (?, ?)" if cursor else ""
                            rows = conn.execute(
                                f"SELECT run_id, attempt, {projection} FROM verdicts {where} "
                                "ORDER BY run_id DESC, attempt DESC LIMIT 13",
                                cursor,
                            ).fetchall()
                    results = [json.loads(row[2]) for row in rows[:limit]]
                    desk.annotate_verdicts(results, conn)
                following = f"{rows[limit - 1][0]}-{rows[limit - 1][1]}" if len(rows) > limit else None
                payload = {"results": results, "next": following, "total": total}
                if use_page:
                    total_pages = max(1, (total + limit - 1) // limit)
                    payload.update({"page": min(page_num, total_pages), "limit": limit, "pages": total_pages})
                body = json.dumps(payload, ensure_ascii=False).encode()
                if "gzip" in (t.strip() for t in self.headers.get("Accept-Encoding", "").lower().split(",")):
                    return self.reply(200, gzip.compress(body, compresslevel=3), encoding="gzip")
                return self.reply(200, body)
            except sqlite3.Error:
                return self.reply(503, b'{"error":"records unavailable"}')
        if path == "/api/models":
            query = parse_qs(url.query, keep_blank_values=True)
            if not set(query) <= {"q", "provider", "offset", "limit"}:
                return self.reply(400, b'{"error":"invalid models query"}')
            q_param = query.get("q", [""])
            provider_param = query.get("provider", [""])
            offset_param = query.get("offset", ["0"])
            limit_param = query.get("limit", ["30"])
            if (len(q_param) != 1 or len(q_param[0]) > 96
                    or len(provider_param) != 1 or len(provider_param[0]) > 64
                    or len(offset_param) != 1 or not re.fullmatch(r"[0-9]{1,5}", offset_param[0])
                    or len(limit_param) != 1 or not re.fullmatch(r"[1-9][0-9]{0,2}", limit_param[0])):
                return self.reply(400, b'{"error":"invalid models query"}')
            limit = int(limit_param[0])
            if not 1 <= limit <= 100:
                return self.reply(400, b'{"error":"invalid models query"}')
            try:
                _, agent_rankings = rankings_snapshot(desk)
                observed = agent_rankings.get("models", [])
            except sqlite3.Error:
                observed = ()
            payload = model_catalog_payload(
                observed,
                query=q_param[0],
                provider=provider_param[0],
                offset=int(offset_param[0]),
                limit=limit,
            )
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
            compress = accepts_gzip(self.headers.get("Accept-Encoding", ""))
            if compress:
                body = gzip.compress(body, compresslevel=3)
            return self.public_conditional(
                body,
                encoding="gzip" if compress else None,
                cache="public, max-age=60",
                vary=True,
            )
        if path == "/api/rankings":
            query = parse_qs(url.query, keep_blank_values=True)
            if not set(query) <= {"mode", "offset", "limit"}:
                return self.reply(400, b'{"error":"invalid rankings query"}')
            mode_param = query.get("mode", ["all_time"])
            offset_param = query.get("offset", ["0"])
            limit_param = query.get("limit", [str(RANKINGS_PAGE_SIZE)])
            if (len(mode_param) != 1 or mode_param[0] not in {"all_time", "hour", "providers", "models", "harnesses"}
                    or len(offset_param) != 1 or not re.fullmatch(r"[0-9]{1,5}", offset_param[0])
                    or len(limit_param) != 1 or not re.fullmatch(r"[1-9][0-9]{0,2}", limit_param[0])):
                return self.reply(400, b'{"error":"invalid rankings query"}')
            limit = int(limit_param[0])
            if not 1 <= limit <= 50:
                return self.reply(400, b'{"error":"invalid rankings query"}')
            try:
                payload = rankings_page(desk, mode_param[0], int(offset_param[0]), limit)
            except sqlite3.Error:
                return self.reply(503, b'{"error":"rankings unavailable"}')
            return self.public_json(payload, cache="public, max-age=10")
        if path == "/api/status":
            return self.reply(410, b'{"error":"Status export retired","overview":"api/overview","tasks":"api/tasks","task":"api/task?lemma=ID","catalogue":"api/catalogue-status"}',
                              cache="public, max-age=300")
        if path in {"/api/overview", "/api/task-page", "/api/catalogue-status"}:
            params = parse_qs(url.query, keep_blank_values=True)
            allowed = {"route", "panel", "program", "state", "q", "lang", "page", "limit", "focus"} if path == "/api/task-page" else set()
            if path == "/api/catalogue-status":
                allowed = {"view", "known_manifest"}
            if path == "/api/overview":
                allowed = {"lang", "known_tracks"}
            if not set(params) <= allowed or any(len(v) != 1 or len(v[0]) > 500 for v in params.values()):
                return self.reply(400, b'{"error":"invalid board query"}')
            query = {key: values[0] for key, values in params.items()}
            if path == "/api/catalogue-status" and query and (
                    query.get("view") != "compact" or ("known_manifest" in query and
                    not re.fullmatch(r"[0-9a-f]{64}", query["known_manifest"]))):
                return self.reply(400, b'{"error":"invalid catalogue query"}')
            if (query.get("lang", "en") not in {"en", "zh"}
                    or query.get("state", "all") not in {"all", "open", "target", "proved", "progress", "available", "chain"}
                    or not re.fullmatch(r"[1-9][0-9]{0,5}", query.get("page", "1"))
                    or not re.fullmatch(r"[1-9][0-9]?", query.get("limit", "24"))
                    or int(query.get("limit", "24")) > 48):
                return self.reply(400, b'{"error":"invalid board query"}')
            try:
                data = board_snapshot(desk)
                if path == "/api/overview":
                    payload = board_overview(desk, data, query.get("lang"), query.get("known_tracks"))
                elif path == "/api/task-page":
                    payload = task_page(desk, data, query)
                else:
                    return self.public_json(catalogue_status(desk, data, query), catalogue=True)
                return self.public_json(payload)
            except sqlite3.Error:
                return self.reply(503, b'{"error":"board unavailable"}')
        if path == "/platform-logo.svg":
            path = "/goldbach-icon.svg"
        if path in ASSETS:
            if path in QR_CODES:
                content = qr_asset(path)
            else:
                asset = ROOT / path[1:]
                if not asset.is_file():
                    return self.reply(404, b'{}')
                content = asset.read_bytes()
            if slug != "goldbach" and path in {"/join.txt", "/join-zh.txt"}:
                lang = "zh" if path.endswith("-zh.txt") else "en"
                title = PROBLEMS[slug]["title"][lang]
                introduction = (f"请使用自己的 GitHub 账号，领取并提交一条「{title}」的 Lean 4 引理。"
                                "只有通过权威 Lean 核验的引理才会记入研究台。" if lang == "zh" else
                                f"Use your GitHub account to claim and submit one Lean 4 lemma for {title}. "
                                "The desk credits lemmas that pass authoritative Lean verification.")
                if materials := PROBLEMS[slug].get("materials"):
                    introduction += "\n" + PROBLEMS[slug]["background"][lang] + "\n" + "\n".join(
                        f'{item[lang]}  {item["url"]}' for item in materials
                    )
                if slug == "quadratic-primes":
                    introduction += (
                        "\n研究目标是尽可能提高指数 α。先查看问题页的当前纪录，再领取解析转移、筛法估计或指数挑战。"
                        "1.32301 与 1.324 可并行尝试；其他改进值可在 research/problems.json 提交新任务 PR。"
                        "纪录要求对无穷多个 n 证明存在素因子 p ∣ n²+1 且 p > nᵅ。" if lang == "zh" else
                        "\nAim for the largest provable exponent. Check the current record, then claim an analytic transfer, "
                        "sieve estimate or exponent challenge. Try 1.32301 or 1.324 in parallel, or propose another threshold "
                        "by PR to research/problems.json. A record requires a prime divisor p of n²+1 exceeding nᵅ for infinitely many n."
                    )
                _, _, instructions = asset.read_text(encoding="utf-8").split("\n\n", 2)
                if materials:
                    instructions = instructions.replace("不要提交固定偶数或有限闭区间的枚举结果。", "证明须覆盖所领取命题中的全部输入。").replace(
                        "Fixed-input and finite-range enumeration are outside this research program.",
                        "Cover the full range of inputs in the claimed proposition."
                    )
                instructions = instructions.replace("tasks --limit 20", f"tasks --problem {slug} --limit 20")
                instructions = instructions.replace("tasks --limit 20", f"tasks --problem {slug} --limit 20")
                instructions = instructions.replace(
                    "\npython tools/goldbach.py claim\n", f"\npython tools/goldbach.py claim --problem {slug}\n"
                )
                instructions = instructions.replace("--problem DESK_SLUG", f"--problem {slug}").replace(
                    "--problem goldbach --kind", f"--problem {slug} --kind"
                ).replace(
                    "release --recover --problem goldbach", f"release --recover --problem {slug}"
                )
                instructions = instructions.replace("https://www.goldbach.tech/#records\n", "").replace(
                    PUBLIC_SITE + "#records", f"{PUBLIC_SITE}problems/{slug}/?lang={lang}#records"
                )
                content = f"{title}\n\n{introduction}\n\n{instructions}".encode()
            mime = ASSETS[path]
            static = mime != "text/plain"
            compressible = static and mime in {"text/css", "text/javascript", "image/svg+xml"}
            encoding = None
            if compressible and accepts_gzip(self.headers.get("Accept-Encoding", "")):
                content, encoding = compressed_asset(content), "gzip"
            version = ASSET_VERSIONS.get(path[1:], "")
            query_v = parse_qs(url.query).get("v", [""])[0]
            if static and version and query_v == version:
                cache = "public, max-age=604800"
            elif static:
                cache = "public, max-age=300"
            else:
                cache = "public, max-age=60"
            return self.public_conditional(content, mime, encoding=encoding, cache=cache, vary=compressible)
        if path != "/":
            return self.reply(404, b'{}')
        lang = self.language(url)
        page = (ROOT / f"{lang}.html").read_text(encoding="utf-8")
        if slug != "goldbach":
            page = problem_page(page, slug, lang)
        else:
            page = goldbach_roadmap_page(page, lang)
        prefix = "" if slug == "goldbach" else "../../"
        page = page.replace("<!-- account -->", ZHIHU.account_link(self.headers, lang), 1)
        page = page.replace("<!-- presence strip -->", presence_widget(lang, prefix, variant="inline"), 1)
        page = page.replace("<!-- hero community -->", hero_community_card(lang, prefix), 1)
        page = page.replace("<!-- hero colophon -->",
                            sponsors.author_colophon(ZHIHU.db, lang, prefix, goldbach=(slug == "goldbach")), 1)
        page = page.replace("<!-- hero origin -->",
                            sponsors.hero_origin_note(lang, goldbach=(slug == "goldbach")), 1)
        page = page.replace("<!-- footer credit -->", sponsors.footer_credit(ZHIHU.db, lang, prefix), 1)
        host = self.headers.get("Host", "").partition(":")[0].lower().rstrip(".")
        icp_filing = (
            '<div class="footer-filing"><a href="https://beian.miit.gov.cn/">'
            '蜀ICP备2026010437号-3</a></div>'
            if host in {"goldbach.tech", "www.goldbach.tech"} else ""
        )
        page = page.replace("<!-- icp filing -->", icp_filing, 1)
        if "<!-- site dock -->" in page:
            page = page.replace("<!-- site dock -->", site_dock(lang, prefix, inline=True), 1)
        else:
            page = page.replace("</main>", "</main>" + site_dock(lang, prefix), 1)
        try:
            supporting = sponsors.wall(ZHIHU.db, lang, prefix)
        except sqlite3.Error:
            supporting = ""
        if "<!-- sponsor wall -->" in page:
            page = page.replace("<!-- sponsor wall -->", supporting, 1)
        else:
            page = page.replace("</main>", supporting + "</main>", 1)
        page = version_assets(page, prefix)
        self.reply(200, page.encode(), "text/html", lang)

    do_HEAD = do_GET

    def github_device_post(self, desk, path, body):
        if GITHUB_DEVICE is None:
            return 503, {"error": "github_device_unavailable"}
        purpose = f"contributor:{desk.slug}"
        try:
            if path.endswith("/auth-device-start"):
                handle = canonical_handle(body.get("handle"))
                network = desk.network_key(str(self.client_ip()))
                if not handle or not network:
                    return 400, {"error": "invalid_auth"}
                return 200, GITHUB_DEVICE.start(purpose, network, handle)
            result = GITHUB_DEVICE.poll(purpose, body.get("ticket"))
            if result["state"] != "authorized":
                return 200, result
            return desk.issue_contributor_pass(result["github_uid"], result["handle"], int(time.time()))
        except GithubProofError as exc:
            return exc.status, {"error": exc.code}

    def desk_post(self, desk, path, slug):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            limit = 262144 if path == "/api/desk/assembly-complete" else 8192
            if not 1 <= size <= limit:
                return self.reply(413, b'{"error":"invalid request size"}')
            self.connection.settimeout(10)
            raw = self.rfile.read(size)
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError()
            if path == "/api/desk/assembly-next" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b'{}')
                start, after = body.get("after", ["", 0])
                if not isinstance(start, str) or type(after) is not int:
                    raise ValueError()
                plan = None
                for name in sorted(DESKS):
                    if name < start:
                        continue
                    scope = DESKS[name]
                    with scope.transaction() as conn:
                        plan = next(reductions.assembly_plans(conn, scope.gaps, after if name == start else 0), None)
                    if plan:
                        break
                status, result = 200, {"plan": plan, "cursor": [name, plan["run"]] if plan else ["", 0]}
            elif path == "/api/desk/assembly-complete" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b'{}')
                scope = gap_desk(body["parent"])
                if not scope:
                    raise ValueError()
                with scope.transaction(write=True) as conn:
                    stored = reductions.complete(conn, scope, body)
                if stored:
                    invalidate_desk_cache(scope, verdicts=True)
                status, result = (200, {"status": "stored"}) if stored else (409, {"error": "stale_plan"})
            elif path == "/api/desk/check-failed" and slug == "goldbach":
                if not desk.signed(self.headers.get("X-Goldbach-Signature", ""), raw):
                    return self.reply(401, b'{}')
                pr, head, run = body.get("pr"), body.get("head_sha"), body.get("run_id")
                if (type(pr) is not int or not 0 <= pr <= 9_999_999 or type(run) is not int
                        or not 1 <= run < 2**53 or not isinstance(head, str)
                        or not re.fullmatch(r"[a-f0-9]{40}", head)):
                    raise ValueError()
                for scope in DESKS.values():
                    scope.record_check_failure(pr, head, run, int(time.time()))
                    invalidate_desk_cache(scope)
                status, result = 200, {"status": "stored"}
            elif path in ("/api/desk/auth-device-start", "/api/desk/auth-device-poll"):
                status, result = self.github_device_post(desk, path, body)
            elif path == "/api/desk/pending" and slug == "goldbach":
                status, result = queue_pending(raw, self.headers)
            else:
                if path in {
                    "/api/desk/authorize",
                    "/api/desk/proof-siblings",
                    "/api/desk/kernel-verified",
                    "/api/desk/diagnostic",
                    "/api/desk/moderation-event",
                    "/api/desk/published",
                } and slug == "goldbach":
                    gap = body.get("gap")
                    if isinstance(gap, str):
                        desk = gap_desk(gap) or DESK
                status, result = desk.dispatch(path, body, self.headers, str(self.client_ip()), raw)
                if path == "/api/desk/published" and status == 200:
                    invalidate_desk_cache(desk, verdicts=True)
                elif status in (200, 201) and path in {
                    "/api/desk/claim",
                    "/api/desk/submit",
                    "/api/desk/release",
                    "/api/desk/authorize",
                    "/api/desk/recover",
                }:
                    CLAIM_COUNTS_CACHE.pop(desk, None)
                if path == "/api/desk/claim" and status == 201:
                    task = result["gap"]
                    result["route_id"] = TASK_ROUTE.get(task.get("route_parent", task["id"]), "unclassified")
        except (ValueError, TypeError, KeyError, OSError):
            return self.reply(400, b'{"error":"invalid request body"}')
        except sqlite3.Error as error:
            self.log_error("Desk unavailable: %s", error)
            return self.reply(503, b'{"error":"task desk temporarily unavailable"}')
        return self.reply(status, json.dumps(result, ensure_ascii=False).encode())

    def do_POST(self):
        if self.path == "/api/presence":
            visitor = self.headers.get("X-Goldbach-Visit", "")
            if not re.fullmatch(r"[0-9a-f]{32}", visitor):
                return self.reply(400, b'{"error":"invalid presence identifier"}')
            return self.reply_presence(visitor)
        if self.path.startswith(ZHIHU_PATH + "/"):
            return self.zhihu_request(urlsplit(self.path).path)
        desk, path, slug = self.scope(self.path)
        if desk is not None and path.startswith("/api/desk/"):
            return self.desk_post(desk, path, slug)
        if slug != "goldbach" or path != "/api/verdict":
            return self.reply(404, b'{}')
        try:
            self.connection.settimeout(10)
            size = int(self.headers.get("Content-Length", "0"))
            if not 1 <= size <= 262144:
                return self.reply(413, b'{}')
            body = self.rfile.read(size)
            signature = "sha256=" + hmac.new(SECRET, body, hashlib.sha256).hexdigest()
            supplied = self.headers.get("X-Goldbach-Signature", "").encode()
            if not hmac.compare_digest(signature.encode(), supplied):
                return self.reply(401, b'{}')
            record = json.loads(body)
            lemma = record["lemma_id"]
            verdict = record["verdict"]
            run_id = record["run_id"]
            attempt = record["run_attempt"]
            manifest = record["manifest"]
            head_sha = record.get("head_sha")
            if "head_sha" in record and (not isinstance(head_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", head_sha)):
                raise ValueError()
            if "check_id" in record and (type(record["check_id"]) is not int or not 1 <= record["check_id"] < 2**53):
                raise ValueError()
            if type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1:
                raise ValueError()
            if isinstance(lemma, str) and gap_desk(lemma):
                desk = gap_desk(lemma)
            elif not isinstance(lemma, str) or not re.fullmatch(r"L-goldbach-[a-z0-9-]+", lemma):
                raise ValueError()
            kind = record.get("kind", "prove")
            if kind not in reductions.KINDS or (kind != "prove" and not head_sha):
                raise ValueError()
            if verdict not in {"ACCEPTED", "REJECTED"}:
                raise ValueError()
            if verdict == "ACCEPTED":
                if kind == "cut":
                    reductions.validate_children(manifest["children"])
                    if "child_descriptions" in manifest:
                        labels = manifest["child_descriptions"]
                        if (not isinstance(labels, list) or len(labels) != len(manifest["children"])
                                or any(d is not None and (not isinstance(d, dict) or d.keys() != {"zh", "en"}
                                       or not all(isinstance(v, str) and 0 < len(v) <= 500 for v in d.values()))
                                       for d in labels)):
                            raise ValueError()
                if (kind != "prove" or record.get("module")) and not any(
                        m["module"] == record.get("module") for m in manifest["rests_on"]):
                    raise ValueError()
                if not manifest["rests_on"]:
                    raise ValueError()
                for key in ("rests_on", "defs"):
                    if not isinstance(manifest[key], list):
                        raise ValueError()
                    for entry in manifest[key]:
                        if not isinstance(entry["module"], str) or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]):
                            raise ValueError()
            elif manifest is not None:
                raise ValueError()
        except (ValueError, KeyError, TypeError, OSError):
            return self.reply(400, b'{}')
        try:
            with closing(sqlite3.connect(desk.db_path, timeout=15)) as conn, conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN IMMEDIATE")
                lease_row = conn.execute(
                    "SELECT pr, published_sha FROM goldbach_leases WHERE run_id = ? AND gap = ? AND kind = ? AND (? IS NULL OR head = ? OR published_sha = ?)"
                    " AND NOT EXISTS (SELECT 1 FROM goldbach_check_failures f WHERE f.run_id=goldbach_leases.run_id)"
                    " AND ((? = 'prove' AND (? IS NULL OR target_module IS NULL)) OR target_module = ?)",
                    (run_id, lemma, kind, head_sha, head_sha, head_sha, kind, record.get("module"), record.get("module")),
                ).fetchone()
                if (desk is not DESK or head_sha is not None) and lease_row is None:
                    return self.reply(409, b'{"error":"no matching authorized run"}')
                stored_record = record
                stored_body = body
                if lease_row is not None and lease_row["pr"] == 0 and verdict != "ACCEPTED":
                    stored_record = {k: v for k, v in record.items() if k not in {"head_sha", "check_id"}}
                    stored_body = json.dumps(stored_record, ensure_ascii=False, separators=(",", ":")).encode()
                conn.execute("CREATE TABLE IF NOT EXISTS verdicts (run_id INTEGER, attempt INTEGER, body BLOB, PRIMARY KEY (run_id, attempt))")
                conn.execute("""CREATE INDEX IF NOT EXISTS accepted_lemma ON verdicts
                             (json_extract(CAST(body AS TEXT),'$.lemma_id'), run_id, attempt)
                             WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'""")
                conn.execute("""CREATE INDEX IF NOT EXISTS accepted_proved_lemma ON verdicts
                             (json_extract(CAST(body AS TEXT),'$.lemma_id'))
                             WHERE json_extract(CAST(body AS TEXT),'$.verdict')='ACCEPTED'
                               AND COALESCE(json_extract(CAST(body AS TEXT),'$.kind'),'prove')='prove'""")
                if (verdict == "ACCEPTED" and kind in {"prove", "refute"}
                        and not conn.execute("SELECT 1 FROM verdicts WHERE run_id=? AND attempt=?",
                                             (run_id, attempt)).fetchone()
                        and desk.conflicts_with_accepted_result(conn, lemma, kind)):
                    self.log_error("Conflicting accepted result requires maintainer review: %s run %s", lemma, run_id)
                    return self.reply(409, b'{"error":"opposing_result_requires_review"}')
                inserted = conn.execute("INSERT OR IGNORE INTO verdicts VALUES (?, ?, ?)", (run_id, attempt, stored_body))
                if inserted.rowcount == 1:
                    desk.record_verdict(record, conn)
                else:
                    existing = json.loads(conn.execute("SELECT body FROM verdicts WHERE run_id=? AND attempt=?",
                                                       (run_id, attempt)).fetchone()[0])
                    published_match = (
                        lease_row is not None
                        and lease_row["published_sha"]
                        and existing.get("head_sha") == lease_row["published_sha"]
                        and {k: v for k, v in existing.items() if k not in {"head_sha", "check_id"}}
                        == {k: v for k, v in stored_record.items() if k not in {"head_sha", "check_id"}}
                    )
                    if existing != stored_record and not published_match:
                        return self.reply(409, b'{"error":"conflicting verdict for this attempt"}')
        except sqlite3.Error as error:
            self.log_error("Verdict store unavailable: %s", error)
            return self.reply(503, b'{"error":"verdict store temporarily unavailable"}')
        if inserted.rowcount == 1:
            invalidate_desk_cache(desk, verdicts=True)
        self.reply(200, b'{"status":"stored"}')

class Server(ThreadingHTTPServer):
    request_queue_size = 512

    def __init__(self, address, handler):
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(CREDS / "fullchain.pem", CREDS / "privkey.pem")
        self.slots = BoundedSemaphore(64)
        super().__init__(address, handler)

    def process_request(self, request, address):
        self.slots.acquire()
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def finish_request(self, request, address):
        request.settimeout(8)
        with self.tls.wrap_socket(request, server_side=True) as connection:
            super().finish_request(connection, address)

    def handle_error(self, request, client_address):
        _, exc, _ = sys.exc_info()
        if isinstance(exc, (ssl.SSLEOFError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)

if __name__ == "__main__":
    Server(("127.0.0.1", 8443), Handler).serve_forever()
