#!/usr/bin/env python3
"""Always-on eBay Browse API watcher for RTX 4090 / 5090 deals."""

from __future__ import annotations

import argparse
import base64
import fcntl
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DIR = Path(__file__).resolve().parent
CONFIG_PATH = DIR / "config.json"
STATE_PATH = DIR / "state.json"
HEARTBEAT_PATH = DIR / "heartbeat.json"
LOCK_PATH = DIR / "api_watch.lock"
WEBHOOK_URL = "https://api2.cursor.sh/automations/webhook/45d1d8a1-e26d-5a35-bdf1-7e40b1ed5531"
WEBHOOK_SECRET_ENV = "ROUTINE_WEBHOOK_SECRET_45D1D8A1E26D"
TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
SCOPE = "https://api.ebay.com/oauth/api_scope"
MARKETPLACE = "EBAY_US"
CATEGORY_ID = "27386"
SEARCH_FILTER = (
    "buyingOptions:{FIXED_PRICE|BEST_OFFER},itemLocationCountry:US,deliveryCountry:US"
)

_token: str | None = None
_token_expires_at: float = 0.0


def now_et() -> datetime:
    return datetime.now(ET)


def ts_log() -> str:
    return now_et().strftime("%Y-%m-%d %H:%M:%S %Z")


def log(msg: str) -> None:
    print(f"{ts_log()} {sanitize(msg)}", flush=True)


def sanitize(msg: str) -> str:
    msg = re.sub(r"(?i)(Bearer\s+)\S+", r"\1[REDACTED]", msg)
    msg = re.sub(r"(?i)(Basic\s+)\S+", r"\1[REDACTED]", msg)
    for key in (
        "EBAY_APP_ID",
        "EBAY_CERT_ID",
        "ROUTINE_WEBHOOK_SECRET_45D1D8A1E26D",
        "EBAY_APP",
        "EBAY_CERT",
    ):
        val = os.environ.get(key)
        if val:
            msg = msg.replace(val, "[REDACTED]")
    return msg


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open() as f:
        return json.load(f)


def default_state() -> dict[str, Any]:
    return {
        "seen_ids": [],
        "alerted_ids": [],
        "risky_sellers_alerted": [],
        "posts": [],
        "consecutive_failures": 0,
        "last_error_post_ts": None,
        "baseline_done": False,
    }


def load_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return default_state()
    try:
        with STATE_PATH.open() as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"state.json unreadable ({e}); starting fresh")
        return default_state()
    base = default_state()
    base.update(data)
    for k in ("seen_ids", "alerted_ids", "risky_sellers_alerted", "posts"):
        if not isinstance(base.get(k), list):
            base[k] = []
    return base


def save_state(state: dict[str, Any]) -> None:
    tmp = STATE_PATH.with_suffix(".json.tmp")
    # Cap post history so the file cannot grow forever.
    posts = list(state.get("posts") or [])
    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    state["posts"] = [p for p in posts if (p.get("ts") or "") >= cutoff]
    # Cap seen_ids to a reasonable window (keep newest 5000).
    seen = list(state.get("seen_ids") or [])
    if len(seen) > 5000:
        state["seen_ids"] = seen[-5000:]
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(STATE_PATH)


def write_heartbeat(payload: dict[str, Any]) -> None:
    payload = dict(payload)
    payload["ts"] = now_et().isoformat()
    tmp = HEARTBEAT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    tmp.replace(HEARTBEAT_PATH)


def require_env(*names: str) -> None:
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        log(f"missing required env: {', '.join(missing)}")
        sys.exit(1)


def get_token(force: bool = False) -> str:
    global _token, _token_expires_at
    if not force and _token and time.time() < _token_expires_at - 120:
        return _token
    app_id = os.environ["EBAY_APP_ID"]
    cert_id = os.environ["EBAY_CERT_ID"]
    basic = base64.b64encode(f"{app_id}:{cert_id}".encode()).decode()
    body = urllib.parse.urlencode(
        {"grant_type": "client_credentials", "scope": SCOPE}
    ).encode()
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Authorization": f"Basic {basic}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            data = json.loads(raw.decode())
    except urllib.error.HTTPError as e:
        # Do not include body if it might echo credentials; just status.
        raise RuntimeError(f"oauth HTTP {e.code}") from None
    token = data.get("access_token")
    if not token:
        raise RuntimeError("oauth response missing access_token")
    expires_in = int(data.get("expires_in") or 7200)
    _token = token
    _token_expires_at = time.time() + expires_in
    log(f"oauth token refreshed expires_in={expires_in}s")
    return _token


def http_get_json(url: str, headers: dict[str, str], timeout: int = 30) -> dict[str, Any]:
    last_err: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"HTTP {e.code} for search") from None
        except Exception as e:
            # IncompleteRead / transient network
            last_err = e
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"search read failed: {last_err}") from last_err


def search_model(query: str) -> list[dict[str, Any]]:
    token = get_token()
    params = {
        "q": query,
        "category_ids": CATEGORY_ID,
        "filter": SEARCH_FILTER,
        "sort": "newlyListed",
        "limit": "50",
    }
    url = SEARCH_URL + "?" + urllib.parse.urlencode(params)
    headers = {
        "Authorization": f"Bearer {token}",
        "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE,
        "Accept": "application/json",
    }
    try:
        data = http_get_json(url, headers)
    except RuntimeError as e:
        if "HTTP 401" in str(e):
            token = get_token(force=True)
            headers["Authorization"] = f"Bearer {token}"
            data = http_get_json(url, headers)
        else:
            raise
    items = data.get("itemSummaries") or []
    if not isinstance(items, list):
        return []
    return items


# --- title filters ---------------------------------------------------------

MODEL_RE = {
    "4090": re.compile(r"(?<!\d)4090(?!\d)", re.I),
    "5090": re.compile(r"(?<!\d)5090(?!\d)", re.I),
}
CHINA_4090D_RE = re.compile(r"4090\s*[-_]?\s*d\b", re.I)
LAPTOP_RE = re.compile(
    r"\b(laptop|notebook|ultrabook|macbook|razer\s+blade|zephyrus|"
    r"rog\s+flow|legion\s*(pro|slim|5|7)?|blade\s*1[46]|mobile\s+gpu|"
    r"4090m\b|5090m\b|laptop\s+gpu|gpu-7|mxm|xg\s+mobile|rog\s+xg|"
    r"external\s+gpu|egpu)\b",
    re.I,
)
PREBUILT_RE = re.compile(
    r"\b(pre[-\s]?built|gaming\s+pc|gaming\s+desktop|desktop\s+pc|"
    r"complete\s+(pc|desktop|build|system|bundle)|whole\s+pc|full\s+pc|"
    r"used\s+pc|windows\s*1[01]\s+pc|custom\s+pc\s+build|"
    r"ibuypower|i\s*buy\s*power|cyberpower|skytech|digital\s+storm|"
    r"origin\s+pc|nzxt\s+prebuilt|prebuilt\s+pc|workstation\s+pc|"
    r"full\s+system|entire\s+pc|pc\s+bundle|ai\s+box|mini\s+pc)\b",
    re.I,
)
BOX_ONLY_RE = re.compile(
    r"\b((empty|retail|original|oem)?\s*box\s+only|empty\s+box|"
    r"box\s+only\s+(no|w/?o)|no\s+(gpu|card|graphics)\s+box|"
    r"box\s+no\s+(gpu|card)|packaging\s+only)\b",
    re.I,
)
PARTS_RE = re.compile(
    r"\b(for\s+parts|parts\s+only|part\s+only|not\s+working|"
    r"doesn'?t\s+work|does\s+not\s+work|non[-\s]?working|"
    r"broken|defective|untested\s+for\s+parts|not\s+functional|"
    r"no\s+power|dead\s+(gpu|card)|needs\s+repair|for\s+repair|"
    r"no\s+core|no\s+vram|no\s+core\s*(&|and)\s*vram|"
    r"pcb\s+only|pcb\s+of|bare\s+(pcb|board|chip)|no\s+shell|"
    r"just\s+the\s+chip)\b",
    re.I,
)
READ_DESC_PARTS_RE = re.compile(
    r"(read\s+(the\s+)?desc(ription)?(.{0,40})?\b(parts|broken|not\s+working|issues?|defect)|"
    r"\b(parts|broken|not\s+working|issues?|defect).{0,40}read\s+(the\s+)?desc)",
    re.I,
)
ACCESSORY_ONLY_RE = re.compile(
    r"\b(waterblock\s+only|water\s*block\s+only|cooler\s+only|"
    r"block\s+only|backplate\s+only|shroud\s+only|bracket\s+only|"
    r"anti[-\s]?sag\s+only|replacement\s+cooler)\b",
    re.I,
)
WATERBLOCK_RE = re.compile(r"\b(water\s*block|waterblock)\b", re.I)
CARD_CONTEXT_RE = re.compile(
    r"\b(with|w/|installed|includes|hydro|water[-\s]?cooled|"
    r"liquid[-\s]?cooled|graphics\s+card|geforce|video\s+card|"
    r"gpu\b|founders|fe\b)\b",
    re.I,
)
ALIENWARE_LAPTOP_RE = re.compile(
    r"\balienware\b.*\b(m15|m16|m18|x14|x16|x17|laptop|notebook|area[\s-]?51)\b|"
    r"\b(m15|m16|m18|x14|x16|x17|laptop|notebook)\b.*\balienware\b",
    re.I,
)


PARTS_CONDITIONS = {
    "for parts or not working",
    "for parts",
    "not working",
}
PARTS_CONDITION_IDS = {"7000"}


def is_parts_condition(item: dict[str, Any]) -> bool:
    cond = (item.get("condition") or "").strip().lower()
    if cond in PARTS_CONDITIONS:
        return True
    cid = str(item.get("conditionId") or "").strip()
    return cid in PARTS_CONDITION_IDS


def classify_title(title: str) -> str | None:
    """Return '4090', '5090', or None if the title is not a real card listing."""
    if not title or not title.strip():
        return None
    t = title.strip()
    is_4090 = bool(MODEL_RE["4090"].search(t)) and not CHINA_4090D_RE.search(t)
    is_5090 = bool(MODEL_RE["5090"].search(t))
    if is_4090 and is_5090:
        # Combo or junk; skip rather than guess.
        return None
    model = "4090" if is_4090 else ("5090" if is_5090 else None)
    if not model:
        return None
    if LAPTOP_RE.search(t) or ALIENWARE_LAPTOP_RE.search(t):
        return None
    if PREBUILT_RE.search(t):
        return None
    if BOX_ONLY_RE.search(t):
        return None
    if PARTS_RE.search(t) or READ_DESC_PARTS_RE.search(t):
        return None
    if ACCESSORY_ONLY_RE.search(t):
        return None
    if WATERBLOCK_RE.search(t) and not CARD_CONTEXT_RE.search(t):
        return None
    return model


def parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def item_price(item: dict[str, Any]) -> float | None:
    price = item.get("price") or {}
    return parse_float(price.get("value"))


def item_shipping(item: dict[str, Any]) -> float | None:
    opts = item.get("shippingOptions") or []
    costs: list[float] = []
    for opt in opts:
        if not isinstance(opt, dict):
            continue
        sc = opt.get("shippingCost") or {}
        v = parse_float(sc.get("value") if isinstance(sc, dict) else None)
        if v is not None:
            costs.append(v)
    if not costs:
        return None
    return min(costs)


def item_created(item: dict[str, Any]) -> datetime | None:
    for key in ("itemCreationDate", "itemOriginDate", "listingDate", "creationDate"):
        raw = item.get(key)
        if not raw or not isinstance(raw, str):
            continue
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
    return None


def seller_info(item: dict[str, Any]) -> tuple[str, float | None, int | None]:
    seller = item.get("seller") or {}
    name = seller.get("username") or ""
    pct = parse_float(seller.get("feedbackPercentage"))
    score_raw = seller.get("feedbackScore")
    try:
        score = int(score_raw) if score_raw is not None else None
    except (TypeError, ValueError):
        score = None
    return name, pct, score


def listing_url(item: dict[str, Any]) -> str:
    return item.get("itemWebUrl") or item.get("itemHref") or ""


def minutes_ago(created: datetime | None, now: datetime) -> int | None:
    if created is None:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max(0, int((now - created).total_seconds() // 60))


def seller_decision(
    cfg: dict[str, Any],
    pct: float | None,
    score: int | None,
    total: float,
    threshold: float,
    seller: str,
    already_risky: set[str],
) -> tuple[bool, bool]:
    """Return (alert_ok, risky_flag)."""
    min_pct = float(cfg["seller"]["min_feedback_pct"])
    min_score = int(cfg["seller"]["min_feedback_score"])
    ratio = float(cfg["seller"]["zero_feedback_alert_ratio"])
    is_zero = (pct is not None and pct == 0.0) or (
        (pct is None or pct == 0.0) and (score is None or score == 0)
    )
    far_under = total <= threshold * ratio
    if is_zero:
        if not far_under:
            return False, True
        key = seller.strip().lower() or "__unknown__"
        if key in already_risky:
            return False, True
        return True, True
    if pct is None or pct < min_pct:
        return False, False
    if score is None or score < min_score:
        return False, False
    return True, False


def build_listing(
    item: dict[str, Any],
    model: str,
    cfg: dict[str, Any],
    now: datetime,
    risky: bool,
) -> dict[str, Any] | None:
    price = item_price(item)
    if price is None:
        return None
    shipping = item_shipping(item)
    total = price + (shipping if shipping is not None else 0.0)
    model_cfg = cfg["models"][model]
    threshold = float(model_cfg["threshold"])
    median = model_cfg.get("median")
    under_median = None
    if median is not None:
        under_median = round(float(median) - total, 2)
    created = item_created(item)
    seller, pct, score = seller_info(item)
    net = round(total - float(cfg["resale_4080_net"]), 2)
    payload = {
        "model": model,
        "title": item.get("title") or "",
        "price": round(price, 2),
        "shipping": None if shipping is None else round(shipping, 2),
        "total": round(total, 2),
        "under_median": under_median,
        "net_after_4080": net,
        "condition": item.get("condition") or item.get("conditionId") or "",
        "seller": seller,
        "feedback_pct": pct,
        "feedback_score": score,
        "listed_at": created.astimezone(ET).isoformat() if created else None,
        "minutes_ago": minutes_ago(created, now),
        "url": listing_url(item),
        "item_id": item.get("itemId") or "",
        "risky": risky,
        "threshold": threshold,
        "shipping_known": shipping is not None,
    }
    return payload


def qualifies_price(listing: dict[str, Any], cfg: dict[str, Any]) -> bool:
    model = listing["model"]
    threshold = float(cfg["models"][model]["threshold"])
    return listing["total"] <= threshold


def webhook_headers() -> dict[str, str]:
    secret = os.environ.get(WEBHOOK_SECRET_ENV) or ""
    return {
        "Authorization": f"Bearer {secret}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def post_webhook(payload: dict[str, Any], timeout: int = 30) -> tuple[int, str]:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        WEBHOOK_URL, data=body, method="POST", headers=webhook_headers()
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200) or 200
            resp_body = resp.read().decode(errors="replace")[:500]
            return int(status), resp_body
    except urllib.error.HTTPError as e:
        resp_body = ""
        try:
            resp_body = e.read().decode(errors="replace")[:500]
        except Exception:
            pass
        return int(e.code), resp_body


def posts_in_window(state: dict[str, Any], seconds: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()
    n = 0
    for p in state.get("posts") or []:
        ts = p.get("ts") or ""
        if ts >= cutoff:
            n += 1
    return n


def can_post(state: dict[str, Any], cfg: dict[str, Any]) -> bool:
    alerts = cfg["alerts"]
    if posts_in_window(state, 3600) >= int(alerts["max_posts_per_hour"]):
        return False
    if posts_in_window(state, 86400) >= int(alerts["max_posts_per_day"]):
        return False
    return True


def record_post(state: dict[str, Any], typ: str) -> None:
    state.setdefault("posts", []).append(
        {"ts": datetime.now(timezone.utc).isoformat(), "type": typ}
    )


def fetch_all() -> tuple[list[dict[str, Any]], list[str]]:
    """Return (raw items, errors). Two queries per cycle."""
    errors: list[str] = []
    items: list[dict[str, Any]] = []
    seen_local: set[str] = set()
    # Quotes are required: unquoted q='rtx 4090' is so fuzzy the newest 50
    # are almost all 30/40/50-series cards, and real 4090s never appear.
    for query in ('"rtx 4090"', '"rtx 5090"'):
        try:
            batch = search_model(query)
            log(f"search q={query!r} raw={len(batch)}")
            for it in batch:
                iid = it.get("itemId") or ""
                if iid and iid in seen_local:
                    continue
                if iid:
                    seen_local.add(iid)
                items.append(it)
        except Exception as e:
            errors.append(f"{query}: {e}")
            log(f"search failed q={query!r} err={e}")
    return items, errors


def evaluate_items(
    items: list[dict[str, Any]],
    cfg: dict[str, Any],
    now: datetime,
    already_risky: set[str],
) -> tuple[list[dict[str, Any]], list[str], dict[str, int]]:
    qualified: list[dict[str, Any]] = []
    all_ids: list[str] = []
    stats = {"raw": len(items), "kept": 0, "4090": 0, "5090": 0, "filtered": 0}
    for item in items:
        iid = item.get("itemId") or ""
        if iid:
            all_ids.append(iid)
        title = item.get("title") or ""
        model = classify_title(title)
        if not model or is_parts_condition(item):
            stats["filtered"] += 1
            continue
        stats[model] += 1
        stats["kept"] += 1
        # Price first so we can apply the 0%-feedback far-under exception.
        price = item_price(item)
        if price is None or price <= 0:
            continue
        shipping = item_shipping(item)
        total = price + (shipping if shipping is not None else 0.0)
        threshold = float(cfg["models"][model]["threshold"])
        if total > threshold:
            continue
        floor = float(cfg["models"][model].get("scam_floor") or 0)
        if total < floor:
            stats["scam_skipped"] = stats.get("scam_skipped", 0) + 1
            log(f"scam-floor skip {model} total=${total:.2f} id={item.get('itemId')}")
            continue
        seller, pct, score = seller_info(item)
        ok, risky = seller_decision(
            cfg, pct, score, total, threshold, seller, already_risky
        )
        if not ok:
            continue
        listing = build_listing(item, model, cfg, now, risky)
        if listing is None:
            continue
        if not qualifies_price(listing, cfg):
            continue
        qualified.append(listing)
    return qualified, all_ids, stats


def acquire_lock() -> Any:
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        log("another api_watch.py is already running; exiting")
        sys.exit(0)
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def run_dry() -> int:
    require_env("EBAY_APP_ID", "EBAY_CERT_ID")
    cfg = load_config()
    now = datetime.now(timezone.utc)
    items, errors = fetch_all()
    qualified, _ids, stats = evaluate_items(items, cfg, now, set())
    print(f"{ts_log()} DRY-RUN stats={stats} errors={errors}")
    if not qualified:
        print(f"{ts_log()} DRY-RUN no current qualifying listings")
        return 0
    # Sort best (lowest total) first, 4090 then 5090 mixed by deal tightness.
    qualified.sort(key=lambda L: (L["total"] / L["threshold"], L["total"]))
    print(f"{ts_log()} DRY-RUN qualifying={len(qualified)}")
    for L in qualified:
        ship = "unknown" if L["shipping"] is None else f"${L['shipping']:.2f}"
        risky = " RISKY" if L.get("risky") else ""
        print(
            f"{ts_log()} DRY-RUN{risky} {L['model']} total=${L['total']:.2f} "
            f"(price=${L['price']:.2f} ship={ship}) "
            f"net_after_4080=${L['net_after_4080']:.2f} "
            f"fb={L['feedback_pct']}%/{L['feedback_score']} "
            f"cond={L['condition']!r} "
            f"listed={L['listed_at']} minutes_ago={L['minutes_ago']} "
            f"seller={L['seller']} url={L['url']}"
        )
        print(f"{ts_log()} DRY-RUN   title={L['title']}")
    return 0


def run_test_webhook() -> int:
    require_env(WEBHOOK_SECRET_ENV)
    status, body = post_webhook(
        {"type": "test", "message": "eBay API watcher is live"}
    )
    # Body may be large; keep short and sanitized.
    log(f"test webhook HTTP {status} body={sanitize(body)[:300]!r}")
    print(f"TEST_POST_HTTP_STATUS={status}")
    return 0 if 200 <= status < 300 else 1


def run_cycle(cfg: dict[str, Any], state: dict[str, Any]) -> None:
    now = datetime.now(timezone.utc)
    already_risky = {s.lower() for s in (state.get("risky_sellers_alerted") or [])}
    items, errors = fetch_all()
    if errors and not items:
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
        streak = state["consecutive_failures"]
        log(f"cycle failed streak={streak} errors={errors}")
        write_heartbeat(
            {
                "ok": False,
                "consecutive_failures": streak,
                "last_error": errors[0],
                "alerted": 0,
            }
        )
        want = int(cfg["alerts"]["error_streak"])
        if streak >= want:
            last = state.get("last_error_post_ts")
            silence = timedelta(hours=int(cfg["alerts"]["error_silence_hours"]))
            last_dt = None
            if last:
                try:
                    last_dt = datetime.fromisoformat(last)
                except ValueError:
                    last_dt = None
            recently = last_dt is not None and (now - last_dt) < silence
            if not recently and can_post(state, cfg):
                status, body = post_webhook(
                    {
                        "type": "error",
                        "message": (
                            f"eBay API watcher failed {streak} cycles in a row: "
                            f"{errors[0]}"
                        ),
                    }
                )
                log(f"error webhook HTTP {status}")
                if 200 <= status < 300:
                    record_post(state, "error")
                    state["last_error_post_ts"] = now.isoformat()
        save_state(state)
        return

    # Partial failure still processes what we have, but counts toward streak.
    if errors:
        state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
    else:
        state["consecutive_failures"] = 0

    qualified, all_ids, stats = evaluate_items(items, cfg, now, already_risky)
    seen = set(state.get("seen_ids") or [])
    alerted = set(state.get("alerted_ids") or [])
    baseline_done = bool(state.get("baseline_done"))
    window = int(cfg.get("baseline_alert_minutes") or 30)

    to_alert: list[dict[str, Any]] = []
    newly_seen: list[str] = []

    if not baseline_done:
        # First start: mark everything seen; only alert qualifying items
        # created in the last N minutes.
        for L in qualified:
            iid = L.get("item_id") or ""
            age = L.get("minutes_ago")
            if iid and iid in alerted:
                continue
            if age is not None and age <= window:
                to_alert.append(L)
        for iid in all_ids:
            if iid and iid not in seen:
                newly_seen.append(iid)
        # Also mark qualifying ids that might not be in all_ids? they are.
        state["baseline_done"] = True
        log(
            f"baseline set seen+={len(newly_seen)} total_seen={len(seen)+len(newly_seen)} "
            f"fresh_qualifying={len(to_alert)}"
        )
    else:
        for L in qualified:
            iid = L.get("item_id") or ""
            if not iid:
                continue
            if iid in alerted or iid in seen:
                continue
            to_alert.append(L)
        for iid in all_ids:
            if iid and iid not in seen:
                # Don't mark cap-blocked deals as seen yet.
                ids_alerting = {x.get("item_id") for x in to_alert}
                if iid in ids_alerting:
                    continue
                newly_seen.append(iid)

    posted = 0
    if to_alert:
        if not can_post(state, cfg):
            log(
                f"usage cap hit; holding {len(to_alert)} deal(s) for later "
                f"(hour={posts_in_window(state, 3600)} day={posts_in_window(state, 86400)})"
            )
        else:
            # Drop item_id/threshold/shipping_known from outbound if we want a
            # tight payload; keep risky + core fields the parent needs.
            outbound = []
            for L in to_alert:
                outbound.append(
                    {
                        "model": L["model"],
                        "title": L["title"],
                        "price": L["price"],
                        "shipping": L["shipping"],
                        "total": L["total"],
                        "under_median": L["under_median"],
                        "net_after_4080": L["net_after_4080"],
                        "condition": L["condition"],
                        "seller": L["seller"],
                        "feedback_pct": L["feedback_pct"],
                        "feedback_score": L["feedback_score"],
                        "listed_at": L["listed_at"],
                        "minutes_ago": L["minutes_ago"],
                        "url": L["url"],
                        "risky": L.get("risky", False),
                    }
                )
            status, body = post_webhook({"type": "deal", "listings": outbound})
            log(
                f"deal webhook HTTP {status} listings={len(outbound)} "
                f"body={sanitize(body)[:200]!r}"
            )
            if 200 <= status < 300:
                record_post(state, "deal")
                posted = len(outbound)
                for L in to_alert:
                    iid = L.get("item_id") or ""
                    if iid:
                        alerted.add(iid)
                        newly_seen.append(iid)
                    if L.get("risky") and L.get("seller"):
                        already_risky.add(L["seller"].strip().lower())
            else:
                log("deal post failed; will retry these itemIds next cycle")

    if newly_seen:
        for iid in newly_seen:
            if iid not in seen:
                seen.add(iid)
    state["seen_ids"] = list(seen)
    state["alerted_ids"] = list(alerted)
    state["risky_sellers_alerted"] = sorted(already_risky)
    save_state(state)
    write_heartbeat(
        {
            "ok": not errors,
            "consecutive_failures": state.get("consecutive_failures") or 0,
            "last_error": errors[0] if errors else None,
            "raw": stats["raw"],
            "kept": stats["kept"],
            "filtered": stats["filtered"],
            "kept_4090": stats["4090"],
            "kept_5090": stats["5090"],
            "qualified": len(qualified),
            "alerted": posted,
            "held": max(0, len(to_alert) - posted),
            "seen": len(seen),
        }
    )
    log(
        f"cycle ok raw={stats['raw']} kept={stats['kept']} "
        f"(4090={stats['4090']} 5090={stats['5090']}) filtered={stats['filtered']} "
        f"qualified={len(qualified)} posted={posted} seen={len(seen)}"
    )


def run_loop() -> int:
    require_env("EBAY_APP_ID", "EBAY_CERT_ID", WEBHOOK_SECRET_ENV)
    lock = acquire_lock()
    cfg = load_config()
    poll = int(cfg.get("poll_seconds") or 60)
    log(f"watcher loop start poll={poll}s pid={os.getpid()}")
    try:
        while True:
            started = time.time()
            try:
                state = load_state()
                run_cycle(cfg, state)
            except Exception:
                log("cycle exception:\n" + sanitize(traceback.format_exc()))
                try:
                    state = load_state()
                    state["consecutive_failures"] = (
                        int(state.get("consecutive_failures") or 0) + 1
                    )
                    save_state(state)
                    write_heartbeat(
                        {
                            "ok": False,
                            "consecutive_failures": state["consecutive_failures"],
                            "last_error": "unhandled exception",
                            "alerted": 0,
                        }
                    )
                except Exception:
                    pass
            elapsed = time.time() - started
            sleep_for = max(1.0, poll - elapsed)
            time.sleep(sleep_for)
    finally:
        try:
            lock.close()
        except Exception:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="eBay 4090/5090 API watcher")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print current qualifying listings; do not post or write state",
    )
    parser.add_argument(
        "--test-webhook",
        action="store_true",
        help="POST a one-shot type=test payload and exit",
    )
    args = parser.parse_args()
    if args.dry_run:
        return run_dry()
    if args.test_webhook:
        return run_test_webhook()
    return run_loop()


if __name__ == "__main__":
    sys.exit(main())
