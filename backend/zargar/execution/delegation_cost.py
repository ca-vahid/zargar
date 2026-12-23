"""Rebuild delegated investment from confirmed stock executions, per book and symbol."""

from collections import defaultdict, deque

from sqlalchemy import select

from ..models import Execution, Order, StandingOrder


async def committed(session, did, open_states, bound):
    name = f"claude:delegation:{did}"
    rows = list(
        await session.scalars(
            select(StandingOrder).where(StandingOrder.armed_by == name, StandingOrder.side == "BUY")
        )
    )
    if not rows:
        return 0.0
    repairs = {f"claude:repair:{row.id}" for row in rows}
    rows += list(
        await session.scalars(
            select(StandingOrder).where(StandingOrder.armed_by.in_(repairs), StandingOrder.side == "BUY")
        )
    )
    ids = {oid: r.id for r in rows for oid in [*(r.order_ids or []), r.order_id] if oid}
    tags = {f"standing:{row.id}": row.id for row in rows}
    keys = {(r.portfolio_id, r.symbol) for r in rows}
    query = (
        select(Execution, Order.tags)
        .join(Order, Execution.order_id == Order.id)
        .where(
            Execution.portfolio_id.in_({p for p, _ in keys}),
            Execution.symbol.in_({sym for _, sym in keys}),
            Order.sec_type == "STK",
            Order.symbol == Execution.symbol,
            Order.portfolio_id == Execution.portfolio_id,
            Order.side == Execution.side,
        )
        .order_by(Execution.ts, Execution.id)
    )
    lots = defaultdict(deque)
    executed = defaultdict(float)
    purchased = defaultdict(float)
    for fill, labels in await session.execute(query):
        key = fill.portfolio_id, fill.symbol
        if key not in keys or fill.qty <= 0 or fill.price <= 0:
            continue
        if fill.side == "BUY":
            owner = ids.get(fill.order_id) or next((tags[t] for t in labels or [] if t in tags), None)
            lots[key].append([owner, fill.qty, fill.price])
            executed[owner] += fill.qty * fill.price
            purchased[owner] += fill.qty
        elif fill.side == "SELL":
            left = fill.qty
            while left > 0 and lots[key]:
                lot = lots[key][0]
                sold = min(lot[1], left)
                lot[1] -= sold
                left -= sold
                if lot[1] <= 0:
                    lots[key].popleft()
    total = sum(qty * price for queue in lots.values() for owner, qty, price in queue if owner)
    for row in rows:
        # Without a verifiable purchase retain the historical charge.
        recorded = (row.filled_qty or 0) * (row.avg_fill_price or 0)
        total += max(0, recorded - executed[row.id])
        if row.status in open_states:
            if row.qty and row.max_price and not row.budget:
                # A price improvement on a partial fill cannot be spent a second
                # time by the same quantity-limited order.
                left = max(0, row.qty - max(row.filled_qty or 0, purchased[row.id]))
                total += left * row.max_price
            else:
                total += max(0, (bound(row) or 0) - max(recorded, executed[row.id]))
    return round(total, 2)
