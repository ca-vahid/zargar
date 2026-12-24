"""Exit Plan arithmetic. All deadlines are exchange times."""

from __future__ import annotations

import math
import re
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from zoneinfo import ZoneInfo

from ..marketstructure.market_calendar import is_trading_day, session_close_minutes

ET = ZoneInfo("America/New_York")


def regular(now):
    now = now.astimezone(ET)
    return is_trading_day(now.date()) and 570 <= now.hour * 60 + now.minute < session_close_minutes(
        now.date()
    )


def deadline(timed, day):
    if not timed:
        return None
    close = session_close_minutes(day)
    if "minutesBeforeClose" in timed:
        return max(570, close - timed["minutesBeforeClose"])
    hour, minute = map(int, timed["time"].split(":"))
    return min(close - 1, hour * 60 + minute)


def clock(timed, day):
    m = deadline(timed, day)
    return f"{m // 60:02d}:{m % 60:02d}" if m is not None else None


def number(value):
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Enter a valid number.") from None
    if isinstance(value, bool) or not math.isfinite(n) or n <= 0:
        raise ValueError("Use a positive number.")
    return n


def money(value, up=True):
    d = Decimal(str(number(value)))
    tick = Decimal("0.01" if d >= 1 else "0.0001")
    try:
        return float(d.quantize(tick, rounding=ROUND_CEILING if up else ROUND_FLOOR))
    except ArithmeticError:
        raise ValueError("Enter a valid price.") from None


def price(value, bid):
    raw = str(value).strip().lstrip("$")
    if raw.endswith("%"):
        if not bid:
            raise ValueError("A current bid is needed to calculate a percentage.")
        try:
            raw = Decimal(str(bid)) * (1 + Decimal(raw[:-1]) / 100)
        except ArithmeticError:
            raise ValueError("Check the percentage.") from None
    return money(raw)


def shares(value, total, left):
    raw = str(value).strip().lower()
    if raw == "all":
        n = left
    elif raw == "half":
        n = max(1, total // 2)
    elif raw.endswith("%"):
        percent = number(raw[:-1])
        if percent > 100:
            raise ValueError("Use at most 100% of the holding.")
        n = math.floor(total * percent / 100)
    else:
        n = number(value)
    if n != int(n) or not 1 <= n <= left:
        raise ValueError(f"Choose whole shares. {left} available.")
    return int(n)


def parse(spec, total, bid):
    rows = spec.get("targets", [])
    if not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows):
        raise ValueError("Check the target rows.")
    targets, left = [], total
    for i, row in enumerate(rows):
        raw = row.get("qty")
        if i == len(rows) - 1 and raw in ("", None):
            raw = "all"
        qty = shares(raw, total, left)
        targets.append({"qty": qty, "price": price(row.get("price"), bid)})
        left -= qty
    targets.sort(key=lambda t: t["price"])
    p = spec.get("protection") or {}
    if not isinstance(p, dict):
        raise ValueError("Choose a floor, trailing protection or none.")  # noqa: TRY004 - API validation
    kind = p.get("kind", "none")
    protection = {"kind": kind}
    if kind == "floor":
        protection["price"] = price(p.get("price"), bid)
    elif kind == "trailing":
        unit = p.get("unit", "percent")
        value = number(p.get("value"))
        if unit not in ("percent", "dollars") or (unit == "percent" and value >= 100):
            raise ValueError("Check the trailing amount.")
        protection.update(unit=unit, value=value)
    elif kind != "none":
        raise ValueError("Choose a floor, trailing protection or none.")
    if kind != "none" and p.get("limit") not in (None, ""):
        protection["limit"] = price(p["limit"], bid)
    timed = spec.get("timedExit")
    if timed is not None:
        if not isinstance(timed, dict) or len(timed) != 1:
            raise ValueError("Choose a time or minutes before close.")
        if "minutesBeforeClose" in timed:
            n = number(timed["minutesBeforeClose"])
            if n != int(n) or n > 390:
                raise ValueError("Use 1 to 390 minutes before close.")
            timed = {"minutesBeforeClose": int(n)}
        elif not re.fullmatch(r"09:[3-5]\d|1[0-5]:[0-5]\d", str(timed.get("time", ""))):
            raise ValueError("Choose a time between 09:30 and 15:59 ET.")
    ends = spec.get("ends", "today")
    if ends not in ("today", "until_stopped"):
        raise ValueError("Choose today or until stopped.")
    if not targets and not timed and kind == "none":
        raise ValueError("Add a price, protection or a sale time.")
    if spec.get("backupStop") or spec.get("afterHours"):
        raise ValueError("This broker has not been verified for that feature.")
    return targets, protection, timed, ends


def floor_price(protection, high):
    if protection["kind"] == "floor":
        return protection["price"]
    if protection["kind"] == "trailing" and high:
        amount = protection["value"]
        return round(high - (high * amount / 100 if protection["unit"] == "percent" else amount), 6)
    return None


def quote_time(q):
    # A trade-only update must not reconfirm an old bid or ask.
    return (
        getattr(q, "quote_ts", 0) or getattr(q, "source_ts", 0) or (0 if getattr(q, "last_ts", 0) else q.ts)
    )


def quote_ok(q, now, max_age):
    if (
        not q
        or q.halted
        or getattr(q, "delayed", False)
        or getattr(q, "transform", "")
        or getattr(q, "session", "") in ("pre", "post", "closed")
    ):
        return False
    stamp = quote_time(q)
    return bool(
        stamp
        and 0 <= now.timestamp() * 1000 - stamp <= max_age * 1000
        and math.isfinite(q.bid)
        and math.isfinite(q.ask)
        and 0 < q.bid <= q.ask
    )


def decide(plan, targets, state, quote, now, confirmations):
    """Persist the high, latch a protective exit, and count distinct bid updates only."""
    bid = quote.bid
    stamp = quote_time(quote)
    prior = state.get("session")
    day = str(now.date())
    if prior != day:
        state.pop("breach", None)
        state["session"] = day
    plan.high_water = max(plan.high_water or 0, bid)
    floor = floor_price(plan.protection, plan.high_water)
    if floor and bid <= floor:
        count, last = state.get("breach", [0, 0])
        if stamp - last >= 60_000:
            count, last = 0, 0
        if not last or stamp - last >= 1000:
            count += 1
            state["breach"] = [count, stamp]
        if count >= confirmations or (prior and prior != day and now.hour == 9 and now.minute == 30):
            state["urgent"] = "floor"
        elif not state.get("urgent"):
            return None
    else:
        state.pop("breach", None)
    at = deadline(plan.timed_exit, now.date())
    if at is not None and now.hour * 60 + now.minute >= at and not state.get("urgent"):
        state["urgent"] = "timed"
    if state.get("urgent"):
        return state["urgent"], plan.remaining_qty, None
    if state.get("now"):
        return "now", min(plan.remaining_qty, state["now"]), None
    for t in sorted(targets, key=lambda t: t.price):
        if t.status == "pending" and t.qty > t.filled_qty and bid >= t.price:
            return "target", min(plan.remaining_qty, t.qty - t.filled_qty), t
    return None
