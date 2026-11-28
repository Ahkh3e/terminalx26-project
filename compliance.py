import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import db

DEMO_MODE = os.environ.get("DEMO_MODE") == "1"


def _hm(s):
    h, m = s.split(":")
    return time(int(h), int(m))


def calling_window_ok(when_utc, customer_tz):
    """CRTC UTR calling hours in the called party's local time. Returns (ok, next_allowed_utc)."""
    w = db.rules()["calling_windows"]
    local = when_utc.astimezone(ZoneInfo(customer_tz))
    for day in range(8):
        d = (local + timedelta(days=day)).date()
        lo, hi = w["weekend" if d.weekday() >= 5 else "weekday"]
        start = datetime.combine(d, _hm(lo), local.tzinfo)
        end = datetime.combine(d, _hm(hi), local.tzinfo)
        if day == 0 and start <= local < end:
            return True, when_utc
        if local < start:
            return False, start.astimezone(when_utc.tzinfo)
    raise AssertionError("no calling window in 8 days")


def outbound_allowed(customer, when_utc):
    """Returns (allowed, reason, retry_at)."""
    if customer["dnc"]:
        return False, "dnc", None
    ok, nxt = calling_window_ok(when_utc, customer["timezone"] or db.rules()["shop"]["timezone"])
    if not ok and not DEMO_MODE:
        return False, "blocked_window", nxt
    if not customer["consent_calls"]:
        return False, "no_consent", None
    return (True, "ok", None) if ok else (True, "demo_override_window", None)


def disclosure():
    s = db.rules()["shop"]
    return (f"Hi, this is Sam, the AI assistant at {s['name']}. This call is recorded. "
            f"You can reach the shop directly at {s['phone']}.")


if __name__ == "__main__":
    tor = ZoneInfo("America/Toronto")
    sat_9 = datetime(2026, 11, 28, 9, 0, tzinfo=tor)
    ok, nxt = calling_window_ok(sat_9, "America/Toronto")
    assert not ok and nxt.astimezone(tor).hour == 10, nxt
    assert calling_window_ok(datetime(2026, 11, 30, 21, 0, tzinfo=tor), "America/Toronto")[0]
    ok, nxt = calling_window_ok(datetime(2026, 11, 30, 21, 45, tzinfo=tor), "America/Toronto")
    assert not ok and nxt.astimezone(tor).day == 1 and nxt.astimezone(tor).hour == 9
    # 20:00 Toronto is 17:00 Vancouver: allowed for a BC customer, Toronto rule would also allow; 22:00 Toronto = 19:00 BC
    assert calling_window_ok(datetime(2026, 11, 30, 22, 0, tzinfo=tor), "America/Vancouver")[0]
    print("compliance ok")
