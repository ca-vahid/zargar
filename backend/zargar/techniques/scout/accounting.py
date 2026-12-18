"""Reconcile Scout shadow exits from executions. Never touch a broker, balance or order."""

from __future__ import annotations

import hashlib
import json
import math

from sqlalchemy import or_, select

from ...models import (
    Event,
    Execution,
    ExecutionEvidence,
    ManagedPositionRow,
    Order,
    Portfolio,
    ScoutEntry,
    utcnow,
)


def _equal(a, b):
    return (
        type(a) in (float, int)
        and type(b) in (float, int)
        and math.isfinite(a)
        and math.isfinite(b)
        and math.isclose(a, b, rel_tol=0, abs_tol=1e-6)
    )


async def reconcile_shadow(session, eid, fee, *, commit_changes=False):
    """Accept an exact, isolated long stock round trip. Ambiguity leaves the row alone."""
    s = await session.get(ScoutEntry, eid, with_for_update=commit_changes)
    if (
        not s
        or s.book == "paper"
        or not s.portfolio_id
        or not s.position_id
        or not s.order_id
        or not s.entry_ts
        or not s.qty
        or s.qty <= 0
        or not s.entry_price
        or not s.stop_price
        or not math.isfinite(fee)
        or fee < 0
        or s.status not in ("entered", "closed")
    ):
        return None
    historic = s.status == "closed"
    if historic and (
        s.exit_price is not None
        or not s.exit_ts
        or s.orders_filled != 1
        or not _equal(s.fees, fee)
        or not _equal(s.gross_pnl, 0)
        or not _equal(s.net_pnl, -fee)
    ):
        return None
    pf = await session.get(Portfolio, s.portfolio_id)
    if not pf or pf.kind != "shadow" or pf.book != "scout" or pf.archived or pf.quarantined:
        return None
    m = await session.get(ManagedPositionRow, s.position_id, with_for_update=commit_changes)
    if (
        not m
        or m.status != "closed"
        or m.technique != "scout"
        or m.portfolio_id != pf.id
        or m.symbol != s.ticker
        or len(m.legs or []) != 1
        or not m.state
    ):
        return None
    leg = m.legs[0]
    if leg.get("entryOrderId") != s.order_id or leg.get("symbol") != s.ticker or leg.get("secType") != "STK":
        return None
    prior = [v for v in m.state.get("exits", []) if v.get("filledQty")]
    if historic and (
        prior
        or not str(m.state.get("closeReason", "")).startswith("venue already flat")
        or not _equal(m.state.get("realizedPnl"), 0)
    ):
        return None
    until = s.exit_ts if historic else utcnow()
    if until < s.entry_ts:
        return None
    other = await session.scalar(
        select(ScoutEntry.id)
        .where(
            ScoutEntry.portfolio_id == pf.id,
            ScoutEntry.ticker == s.ticker,
            ScoutEntry.id != s.id,
            ScoutEntry.entry_ts <= until,
            or_(ScoutEntry.exit_ts.is_(None), ScoutEntry.exit_ts >= s.entry_ts),
        )
        .limit(1)
    )
    if other:
        return None
    rows = (
        await session.execute(
            select(Execution, Order, ExecutionEvidence.evidence)
            .join(Order, Order.id == Execution.order_id)
            .outerjoin(ExecutionEvidence, ExecutionEvidence.execution_id == Execution.id)
            .where(
                Execution.portfolio_id == pf.id,
                Execution.symbol == s.ticker,
                or_(Execution.order_id == s.order_id, Execution.ts.between(s.entry_ts, until)),
            )
            .order_by(Execution.ts, Execution.id)
        )
    ).all()
    if len(rows) < 2:
        return None
    buys, sells, totals, orders = [], [], {}, {}
    for f, o, proof in rows:
        buy = o.id == s.order_id
        if (
            o.portfolio_id != pf.id
            or o.technique != "scout"
            or o.sec_type != "STK"
            or o.symbol != s.ticker
            or o.status != "FILLED"
            or f.side != o.side
            or o.side != ("BUY" if buy else "SELL")
            or f.ts > until
            or not proof
            or proof.get("account")
            or proof.get("venue") not in (None, "sim")
            or not all(math.isfinite(x) and x > 0 for x in (f.qty, f.price))
            or "scout:" + s.book not in (o.tags or [])
        ):
            return None
        if not buy and o.order_type == "STP":
            if f"candidate:{s.candidate_id}" not in (o.tags or []) or (
                historic and (o.tif != "GTC" or not _equal(o.stop_price, s.stop_price))
            ):
                return None
        elif not buy and (historic or not any(x.get("orderId") == o.id for x in prior)):
            return None
        totals[o.id] = totals.get(o.id, 0) + f.qty
        orders[o.id] = o
        (buys if buy else sells).append(f)
    if (
        not buys
        or not sells
        or max(x.ts for x in buys) >= min(x.ts for x in sells)
        or not _equal(sum(x.qty for x in sells), s.qty)
        or not _equal(totals[s.order_id], s.qty)
        or not _equal(sum(x.price * x.qty for x in buys) / s.qty, s.entry_price)
        or any(not _equal(orders[k].filled_qty, q) or not _equal(orders[k].qty, q) for k, q in totals.items())
        or any(x.get("orderId") not in orders or x.get("orderId") == s.order_id for x in prior)
        or (historic and len(orders) != 2)
    ):
        return None
    closed = max(x.ts for x in sells)
    gross = math.fsum(x.price * x.qty for x in sells) - math.fsum(x.price * x.qty for x in buys)
    price = math.fsum(x.price * x.qty for x in sells) / s.qty
    fees = fee * len(orders)
    before = {
        "status": s.status,
        "exitPrice": s.exit_price,
        "netPnl": s.net_pnl,
        "fees": s.fees,
        "exitTs": s.exit_ts.isoformat() if s.exit_ts else None,
        "exitReason": s.exit_reason,
    }
    trace = {
        "entry": eid,
        "book": s.book,
        "ticker": s.ticker,
        "candidate": s.candidate_id,
        "before": before,
        "executions": [[f.id, f.order_id, f.side, f.qty, f.price, f.ts.isoformat()] for f, _, _ in rows],
        "gross": round(gross, 6),
        "fees": fees,
        "net": round(gross - fees, 6),
    }
    if commit_changes:
        now = utcnow()
        ms = int(closed.timestamp() * 1000)
        records = [
            v for v in m.state.get("exits", []) if not v.get("filledQty") and v.get("orderId") not in orders
        ]
        for key in orders:
            if key == s.order_id:
                continue
            parts = [x for x in sells if x.order_id == key]
            ts = int(max(x.ts for x in parts).timestamp() * 1000)
            old = next((x for x in prior if x.get("orderId") == key), {})
            records.append(
                {
                    **old,
                    "orderId": key,
                    "leg": s.ticker,
                    "qty": totals[key],
                    "filledQty": totals[key],
                    "kind": old.get("kind", "venue_stop"),
                    "status": "FILLED",
                    "ts": ts,
                    "filledTs": ts,
                    "price": sum(x.qty * x.price for x in parts) / totals[key],
                }
            )
        reason = "Confirmed simulator stop fill"
        m.state = {**m.state, "exits": records, "realizedPnl": gross, "closedMs": ms, "closeReason": reason}
        m.updated_at = now
        s.status, s.exit_ts, s.exit_price, s.updated_at = "closed", closed, price, now
        s.exit_reason, s.reason = reason, reason
        s.gross_pnl, s.fees, s.net_pnl, s.orders_filled = trace["gross"], fees, trace["net"], len(orders)
        session.add(
            Event(
                type="ScoutShadowReconciled",
                aggregate_type="scout",
                aggregate_id=s.candidate_id,
                portfolio_id=pf.id,
                payload={"technique": "scout", **trace},
            )
        )
    return trace


async def audit_missing(session, fee, *, apply_digest=None):
    """A preview digest binds the exact fill set to the single atomic repair."""
    ids = list(
        await session.scalars(
            select(ScoutEntry.id)
            .join(Portfolio, ScoutEntry.portfolio_id == Portfolio.id)
            .where(
                Portfolio.kind == "shadow",
                Portfolio.book == "scout",
                ScoutEntry.book != "paper",
                ScoutEntry.status == "closed",
                ScoutEntry.exit_price.is_(None),
            )
            .order_by(ScoutEntry.id)
        )
    )
    rows = [await reconcile_shadow(session, key, fee, commit_changes=bool(apply_digest)) for key in ids]
    matched = [row for row in rows if row]
    digest = hashlib.sha256(json.dumps(matched, sort_keys=True, allow_nan=False).encode()).hexdigest()
    if apply_digest and (not matched or digest != apply_digest or len(matched) != len(ids)):
        raise ValueError("Shadow evidence changed or contains unresolved entries. Roll back.")
    return {
        "missing": len(ids),
        "matched": len(matched),
        "digest": digest,
        "books": {b: sum(x["book"] == b for x in matched) for b in sorted({r["book"] for r in matched})},
    }
