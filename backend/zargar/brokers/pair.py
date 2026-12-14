"""Two independently pinned gateway sessions. No routing fallback across books."""
from sqlalchemy import select

from ..models import Order


def gateway_bindings(engine):
    cfg = engine.config
    if (cfg.ibkr_quotes or cfg.broker != "ibkr" or cfg.ibkr_host not in ("localhost", "127.0.0.1", "::1")
            or not 0 < cfg.ibkr_paper_port < 65536 or cfg.ibkr_paper_port == cfg.ibkr_port
            or min(cfg.ibkr_client_id, cfg.ibkr_paper_client_id) <= 0):
        raise ValueError("Paired gateways require an independent price feed, distinct loopback ports and positive client IDs")
    out = {}
    for kind, key, account in (("live", "ibkr.portfolio_id", cfg.ibkr_live_account),
                               ("paper", "ibkr.paper_portfolio_id", cfg.ibkr_paper_account)):
        pid = engine.settings.get(key)
        book = engine.positions.portfolio(pid) if pid else None
        if (not book or book.get("kind") != kind or book.get("venue") == "snaptrade" or book.get("archived")
                or not account.strip() or account != account.strip().upper()
                or account.startswith("DU") != (kind == "paper")):
            raise ValueError(f"Check the {kind} portfolio and pinned account before enabling paired gateways")
        out[kind] = (pid, account)
    return out


def bind(engine, broker, pid, account):
    broker.expected_account = account
    broker.bound_portfolio = pid

    async def report(item):
        async with engine.sf() as session:
            owner = await session.scalar(select(Order.portfolio_id).where(Order.id == item.order_id))
        if owner != pid or (item.kind == "fill" and item.evidence.get("account") != account):
            await engine.journal.append("GatewayReportRefused", {"kind": item.kind, "reason": "unbound report"},
                                        portfolio_id=pid)
            return
        await engine.orders.on_report(item)

    broker.on_report = report
