#!/usr/bin/env python3
"""GitHub Actions driver: runs api_watch.run_cycle in a loop until a deadline."""
import json, os, sys, time
import api_watch as w

DEADLINE_S = int(os.environ.get("LOOP_SECONDS", "20700"))  # 5h45m
MAX_BACKOFF = 300

def main() -> int:
    w.require_env("EBAY_APP_ID", "EBAY_CERT_ID", w.WEBHOOK_SECRET_ENV)
    lock = w.acquire_lock()
    cfg = w.load_config()
    poll = int(cfg.get("poll_seconds") or 45)
    end = time.time() + DEADLINE_S
    w.log(f"actions loop start poll={poll}s deadline={DEADLINE_S}s")
    backoff = 0
    n = 0
    while time.time() < end:
        t0 = time.time()
        try:
            w.run_cycle(cfg, w.load_state())
        except Exception as e:
            w.log(f"cycle exception: {type(e).__name__}: {e}")
        n += 1
        err = ""
        try:
            hb = json.load(open(w.HEARTBEAT_PATH))
            err = hb.get("last_error") or ""
        except Exception:
            pass
        if err and any(x in err for x in ("429", "HTTP 5", "oauth", "read failed")):
            backoff = min(MAX_BACKOFF, max(poll, backoff * 2 or poll * 2))
            w.log(f"backoff {backoff}s after error: {err}")
        else:
            backoff = 0
        time.sleep(max(1.0, poll - (time.time() - t0)) + backoff)
    w.log(f"actions loop done cycles={n}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
