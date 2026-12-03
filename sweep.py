"""Full-market sweep + fast new-listing check for eBay RTX 4090/5090 (US)."""
from __future__ import annotations

import csv
import json
import math
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import api_watch as w

FILTER = ("buyingOptions:{FIXED_PRICE|BEST_OFFER|AUCTION},"
          "itemLocationCountry:US,deliveryCountry:US")
QUERIES = {"4090": '"rtx 4090"', "5090": '"rtx 5090"'}
PAGE = 200
MAX_WINDOW = 10000
AUCTION_WINDOW_S = 2 * 3600
DAILY_BUDGET = 4100  # 4,200 hard budget minus ~100/day reserved for stock checks
TOKEN_CALLS_PER_DAY = 12
DIR = w.DIR
CALLS = {"n": 0}


class RateLimited(RuntimeError):
    pass


def search_page(query: str, sort: str, offset: int) -> dict[str, Any]:
    params = {"q": query, "category_ids": w.CATEGORY_ID, "filter": FILTER,
              "sort": sort, "limit": str(PAGE), "offset": str(offset)}
    url = w.SEARCH_URL + "?" + urllib.parse.urlencode(params)
    for attempt in range(2):
        headers = {"Authorization": f"Bearer {w.get_token(force=attempt == 1)}",
                   "X-EBAY-C-MARKETPLACE-ID": w.MARKETPLACE,
                   "Accept": "application/json"}
        CALLS["n"] += 1
        try:
            return w.http_get_json(url, headers)
        except RuntimeError as e:
            s = str(e)
            if "HTTP 401" in s and attempt == 0:
                continue
            if "HTTP 429" in s or "HTTP 5" in s:
                raise RateLimited(s) from None
            raise
    raise RuntimeError("search failed")


def parse_dt(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        d = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def make_record(item: dict[str, Any], cfg: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    title = item.get("title") or ""
    model = w.classify_title(title)
    if not model:
        return None
    opts = item.get("buyingOptions") or []
    auction = "AUCTION" in opts
    bid = (item.get("currentBidPrice") or {}).get("value") if auction else None
    price = w.parse_float(bid) if bid is not None else w.item_price(item)
    if price is None:
        return None
    ship = w.item_shipping(item)
    total = price + (ship if ship is not None else 0.0)
    seller, pct, score = w.seller_info(item)
    end = parse_dt(item.get("itemEndDate"))
    created = w.item_created(item)
    loc = item.get("itemLocation") or {}
    ends_in = int((end - now).total_seconds() // 60) if end else None
    mc = cfg["models"][model]
    return {
        "item_id": item.get("itemId") or "", "model": model, "title": title,
        "price": round(price, 2), "shipping": None if ship is None else round(ship, 2),
        "total": round(total, 2), "condition": item.get("condition") or "",
        "buying_option": "|".join(opts), "auction": auction,
        "bids": item.get("bidCount"), "seller": seller,
        "feedback_pct": pct, "feedback_score": score,
        "location": f"{loc.get('country','')} {loc.get('postalCode','')}".strip(),
        "end_time": end.isoformat() if end else None, "ends_in_min": ends_in,
        "listed_at": created.isoformat() if created else None,
        "url": w.listing_url(item),
        "excluded": "parts/non-card" if w.is_parts_condition(item) else None,
        "threshold": float(mc["threshold"]),
        "under_median": None if mc.get("median") is None else round(float(mc["median"]) - total, 2),
        "net_after_4080": round(total - float(cfg["resale_4080_net"]), 2),
    }


def qualify(rec: dict[str, Any], cfg: dict[str, Any], already_risky: set[str]) -> tuple[bool, bool, str]:
    """(ok, risky, reason)."""
    if rec["excluded"]:
        return False, False, "excluded"
    if rec["item_id"].split("|")[1:2] and rec["item_id"].split("|")[1] in set(cfg.get("suppress_ids") or []):
        return False, False, "suppressed"
    if rec["price"] <= 0 or rec["total"] > rec["threshold"]:
        return False, False, "over"
    floor = float(cfg["models"][rec["model"]].get("scam_floor") or 0)
    if rec["total"] < floor:
        return False, False, "scam_floor"
    ok, risky = w.seller_decision(cfg, rec["feedback_pct"], rec["feedback_score"],
                                  rec["total"], rec["threshold"], rec["seller"], already_risky)
    if not ok:
        return False, risky, "seller"
    if rec["auction"]:
        m = rec["ends_in_min"]
        if m is None or m <= 0 or m * 60 > AUCTION_WINDOW_S:
            return False, risky, "auction_window"
    return True, risky, "ok"


def to_alert_dict(rec: dict[str, Any], risky: bool, prev: float | None) -> dict[str, Any]:
    keys = ("model", "title", "price", "shipping", "total", "under_median", "net_after_4080",
            "condition", "seller", "feedback_pct", "feedback_score", "listed_at", "url",
            "auction", "end_time", "ends_in_min", "buying_option", "bids")
    d = {k: rec[k] for k in keys}
    d["risky"] = risky
    if prev:
        d["price_drop_from_total"] = prev
    return d


def purchasable(iid: str, cfg: dict[str, Any], state: dict[str, Any]) -> bool:
    """get_item check (cached). OUT_OF_STOCK / qty 0 / ended / 404 => False. Errors => False (retry later, not cached)."""
    av = cfg.get("availability") or {}
    ttl = int(av.get("cache_minutes", 30)) * 60
    cache: dict[str, Any] = state.setdefault("avail_cache", {})
    now = time.time()
    for k in [k for k, v in cache.items() if now - v.get("ts", 0) > 4 * ttl]:
        del cache[k]
    hit = cache.get(iid)
    if hit and now - hit["ts"] < ttl:
        return bool(hit["ok"])
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cnt = state.setdefault("avail_checks", {})
    if cnt.get("day") != day:
        cnt.clear(); cnt["day"] = day; cnt["n"] = 0
    if cnt["n"] >= int(av.get("max_checks_per_day", 100)):
        w.log(f"stock-check daily cap reached; not alerting {iid}")
        return False
    cnt["n"] += 1
    url = "https://api.ebay.com/buy/browse/v1/item/" + urllib.parse.quote(iid, safe="")
    headers = {"Authorization": f"Bearer {w.get_token()}", "X-EBAY-C-MARKETPLACE-ID": w.MARKETPLACE,
               "Accept": "application/json"}
    CALLS["n"] += 1
    try:
        d = w.http_get_json(url, headers)
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            cache[iid] = {"ts": now, "ok": False, "why": "404"}
            w.log(f"stock-check {iid} not purchasable: 404")
            return False
        if "HTTP 429" in str(e) or "HTTP 5" in str(e):
            raise RateLimited(str(e)) from None
        w.log(f"stock-check {iid} error {e}; will retry")
        return False
    ok, why = True, "ok"
    ea = d.get("estimatedAvailabilities") or []
    if ea:
        stat = [(x.get("estimatedAvailabilityStatus"), x.get("estimatedAvailableQuantity")) for x in ea]
        if all(st == "OUT_OF_STOCK" or q == 0 for st, q in stat):
            ok, why = False, f"out_of_stock {stat}"
    end = parse_dt(d.get("itemEndDate"))
    if ok and end and end <= datetime.now(timezone.utc):
        ok, why = False, "ended"
    cache[iid] = {"ts": now, "ok": ok, "why": why}
    w.log(f"stock-check {iid} purchasable={ok} {why}")
    return ok


def process(items: list[dict[str, Any]], cfg: dict[str, Any], state: dict[str, Any],
            label: str) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, Any]]]:
    """Evaluate all items. Returns (alert candidates, reason counts, all records)."""
    now = datetime.now(timezone.utc)
    risky_set = {s.lower() for s in (state.get("risky_sellers_alerted") or [])}
    prices: dict[str, float] = state.setdefault("alerted_prices", {})
    for iid in state.get("alerted_ids") or []:
        prices.setdefault(iid, 0.0)  # legacy: never re-alert
    recs, cands = [], []
    counts: dict[str, int] = {}
    for it in items:
        r = make_record(it, cfg, now)
        if r is None:
            continue
        recs.append(r)
        ok, risky, why = qualify(r, cfg, risky_set)
        counts[why] = counts.get(why, 0) + 1
        if not ok:
            if why == "scam_floor":
                w.log(f"scam-floor skip {r['model']} total=${r['total']:.2f} id={r['item_id']}")
            continue
        iid = r["item_id"]
        prev = prices.get(iid)
        if prev is None or (prev > 0 and r["total"] < prev - 0.5):
            if not purchasable(iid, cfg, state):
                counts["not_purchasable"] = counts.get("not_purchasable", 0) + 1
                counts["ok"] -= 1
                continue
            cands.append({"rec": r, "risky": risky, "prev": prev})
    return cands, counts, recs


def post_alerts(cands: list[dict[str, Any]], cfg: dict[str, Any], state: dict[str, Any],
                first_sweep: bool) -> int:
    if not cands:
        return 0
    cands.sort(key=lambda c: c["rec"]["total"])
    if not w.can_post(state, cfg):
        w.log(f"usage cap hit; holding {len(cands)} deal(s) (hour={w.posts_in_window(state,3600)} day={w.posts_in_window(state,86400)})")
        return 0
    payload: dict[str, Any]
    shown = cands
    if first_sweep and len(cands) > 3:
        shown = cands[:10]
        payload = {"type": "deal", "summary": True, "count": len(cands),
                   "message": f"First full sweep: {len(cands)} existing US listings qualify; top {len(shown)} by price.",
                   "listings": [to_alert_dict(c["rec"], c["risky"], c["prev"]) for c in shown]}
    else:
        payload = {"type": "deal",
                   "listings": [to_alert_dict(c["rec"], c["risky"], c["prev"]) for c in cands]}
    status, body = w.post_webhook(payload)
    w.log(f"deal webhook HTTP {status} listings={len(payload['listings'])} total_qualifying={len(cands)}")
    if 200 <= status < 300:
        w.record_post(state, "deal")
        for c in cands:  # summary marks all as alerted so none re-blast
            state["alerted_prices"][c["rec"]["item_id"]] = c["rec"]["total"]
            if c["risky"] and c["rec"]["seller"]:
                rs = set(state.get("risky_sellers_alerted") or [])
                rs.add(c["rec"]["seller"].strip().lower())
                state["risky_sellers_alerted"] = sorted(rs)
        return len(payload["listings"])
    w.log("deal post failed; will retry next cycle")
    return 0


def fast_check(cfg: dict[str, Any], state: dict[str, Any]) -> None:
    items: dict[str, Any] = {}
    for model, q in QUERIES.items():
        data = search_page(q, "newlyListed", 0)
        got = data.get("itemSummaries") or []
        w.log(f"fast q={q!r} total={data.get('total')} raw={len(got)}")
        for it in got:
            items[it.get("itemId") or id(it)] = it
    cands, counts, _ = process(list(items.values()), cfg, state, "fast")
    posted = post_alerts(cands, cfg, state, False)
    state["consecutive_failures"] = 0
    w.save_state(state)
    w.log(f"cycle ok raw={len(items)} reasons={counts} candidates={len(cands)} posted={posted}")


def full_sweep(cfg: dict[str, Any], state: dict[str, Any]) -> tuple[int, int]:
    """Returns (pages fetched, listings). Raises on failure (snapshot untouched)."""
    items: dict[str, Any] = {}
    pages_total = 0
    for model, q in QUERIES.items():
        offset, total, pages, got_n = 0, None, 0, 0
        while True:
            data = search_page(q, "price", offset)
            pages += 1
            got = data.get("itemSummaries") or []
            total = int(data.get("total") or 0) if total is None else total
            got_n += len(got)
            for it in got:
                items[it.get("itemId") or id(it)] = it
            offset += PAGE
            if not got or offset >= min(total, MAX_WINDOW):
                break
        capped = total > MAX_WINDOW
        w.log(f"sweep model={model} us_total={total} pages={pages} fetched={got_n} capped_at_10000={capped}")
        pages_total += pages
    first = not state.get("sweep_baseline_done")
    cands, counts, recs = process(list(items.values()), cfg, state, "sweep")
    posted = post_alerts(cands, cfg, state, first)
    state["sweep_baseline_done"] = True
    for r in cands:
        x = r["rec"]
        w.log(f"QUALIFY {x['model']} total=${x['total']:.2f} {'AUCTION ' if x['auction'] else ''}"
              f"fb={x['feedback_pct']}%/{x['feedback_score']} risky={r['risky']} "
              f"seller={x['seller']} url={x['url']}")
    write_snapshot(recs, cfg)
    state["consecutive_failures"] = 0
    w.save_state(state)
    w.log(f"sweep done pages={pages_total} listings={len(recs)} reasons={counts} "
          f"candidates={len(cands)} posted={posted} first_sweep={first}")
    return pages_total, len(recs)


FIELDS = ["item_id", "model", "title", "price", "shipping", "total", "condition",
          "buying_option", "bids", "seller", "feedback_pct", "feedback_score",
          "location", "end_time", "listed_at", "excluded", "url"]


def write_snapshot(recs: list[dict[str, Any]], cfg: dict[str, Any]) -> None:
    recs = sorted(recs, key=lambda r: (r["model"], r["total"]))
    meta = {"generated_at": datetime.now(timezone.utc).isoformat(), "count": len(recs),
            "by_model": {m: sum(1 for r in recs if r["model"] == m) for m in QUERIES}}
    slim = [{k: r.get(k) for k in FIELDS} for r in recs]
    (DIR / "listings.json").write_text(json.dumps({"meta": meta, "listings": slim}, indent=0))
    with (DIR / "listings.csv").open("w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=FIELDS)
        wr.writeheader()
        wr.writerows(slim)


def sweep_interval(pages: int, fast_poll: int) -> int:
    fast_calls = 2 * 86400 / fast_poll
    budget = DAILY_BUDGET - fast_calls - TOKEN_CALLS_PER_DAY
    if budget <= pages:
        return 3600
    return max(300, int(math.ceil(pages * 86400 / budget / 60.0)) * 60)
