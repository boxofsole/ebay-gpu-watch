#!/usr/bin/env python3
"""GitHub Actions driver: fast new-listing check + periodic full US sweep."""
import os, sys, time
import api_watch as w
import sweep as s

DEADLINE_S = int(os.environ.get("LOOP_SECONDS", "20700"))
FAST_POLL = 60
MAX_BACKOFF = 300


def main() -> int:
    w.require_env("EBAY_APP_ID", "EBAY_CERT_ID", w.WEBHOOK_SECRET_ENV)
    lock = w.acquire_lock()
    cfg = w.load_config()
    start = time.time()
    end = start + DEADLINE_S
    w.log(f"actions loop start fast={FAST_POLL}s deadline={DEADLINE_S}s")
    next_fast, next_sweep = start, start  # sweep first
    sweep_every, backoff, fails = 300, 0, 0
    while time.time() < end:
        now = time.time()
        try:
            if now >= next_sweep:
                c0 = s.CALLS["n"]
                pages, n = s.full_sweep(cfg, w.load_state())
                sweep_every = s.sweep_interval(pages, FAST_POLL)
                per_day = 2 * 86400 / FAST_POLL + pages * 86400 / sweep_every + s.TOKEN_CALLS_PER_DAY
                w.log(f"sweep calls={s.CALLS['n']-c0} next_sweep_in={sweep_every}s "
                      f"projected_calls_per_day={per_day:.0f} budget={s.DAILY_BUDGET}")
                next_sweep = time.time() + sweep_every
                next_fast = time.time() + FAST_POLL
            elif now >= next_fast:
                s.fast_check(cfg, w.load_state())
                next_fast += FAST_POLL
            backoff, fails = 0, 0
        except Exception as e:
            fails += 1
            limited = isinstance(e, s.RateLimited) or "HTTP 4" in str(e) or "HTTP 5" in str(e)
            backoff = min(MAX_BACKOFF, max(30, backoff * 2 or 60)) if limited or True else 0
            w.log(f"cycle exception: {type(e).__name__}: {e}; backoff {backoff}s fails={fails}")
            if now >= next_sweep:
                next_sweep = time.time() + backoff
            next_fast = time.time() + backoff
            st = w.load_state()
            st["consecutive_failures"] = int(st.get("consecutive_failures") or 0) + 1
            w.save_state(st)
        time.sleep(max(1.0, min(next_fast, next_sweep) - time.time()))
    w.log("actions loop done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
