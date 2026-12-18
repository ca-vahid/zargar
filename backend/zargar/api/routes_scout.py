"""Scout research and paper results, plus explicit standing-order permission management.
The permission endpoints never submit an order. The server validates the owner again at activation.

NOTE: no `from __future__ import annotations` - see api/app.py.
"""
import datetime as dt

from fastapi import HTTPException, Query, Request
from pydantic import BaseModel


class PermissionRequest(BaseModel, extra="forbid", strict=True):
    portfolioId: str
    lane: str
    cap: float
    risk: float
    confirm: str


class DossierRequest(BaseModel):
    ticker: str
    refresh: bool = False


def _svc(eng):
    svc = getattr(eng, "scout_service", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="scout layer not attached")
    return svc


def build_scout_routes(app, eng, auth, config) -> None:

    @app.get("/api/scout/candidates", dependencies=[auth])
    async def scout_candidates(days: int = 7, kind: str | None = None):
        return await _svc(eng).candidates(days=min(365, max(0, days)), kind=kind)

    @app.get("/api/scout/status", dependencies=[auth])
    async def scout_status():
        return await _svc(eng).status()

    @app.get("/api/scout/lanes", dependencies=[auth])
    async def scout_lanes():
        svc = _svc(eng)
        if not getattr(eng, "read_only_preview", False):
            await svc.desk.sync_entries()
        return await svc.desk.lanes()

    @app.get("/api/scout/dossiers", dependencies=[auth])
    async def scout_dossiers(limit: int = 30, ticker: str | None = None):
        return await _svc(eng).dossier.list(limit=min(100, max(1, limit)), ticker=ticker)

    @app.get("/api/scout/dossiers/{dossier_id}", dependencies=[auth])
    async def scout_dossier(dossier_id: str):
        d = await _svc(eng).dossier.get(dossier_id)
        if d is None:
            raise HTTPException(status_code=404, detail="no such dossier")
        return d

    @app.post("/api/scout/dossiers", dependencies=[auth])
    async def scout_dossier_request(body: DossierRequest):
        """Start (or reuse today's) research note for one ticker. Reads public data and makes at most one
        model call under its own daily cap; places no order and changes no setting."""
        try:
            return await _svc(eng).dossier.request(body.ticker, refresh=body.refresh)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/scout/reports", dependencies=[auth])
    async def scout_reports(limit: int = 10):
        return await _svc(eng).desk.reports(limit=min(60, max(1, limit)))

    # ---- research, a separate broker paper panel and the owner's explicit standing permission
    @app.post("/api/scout/permission", dependencies=[auth])
    async def authorize_scout(body: PermissionRequest, request: Request):
        from ..auth import client_class
        user = getattr(request.state, "user", None) or {}
        if (not config.google_client_id or not config.google_allowed_emails
                or client_class(request) != "desktop" or user.get("provider") != "google"):
            raise HTTPException(403, "Sign in on desktop to authorize a live order")
        try:
            return await eng.scout_permission.authorize(body.portfolioId, body.lane, body.cap, body.risk, body.confirm)
        except ValueError as exc:
            raise HTTPException(400, str(exc))

    @app.post("/api/scout/permission/revoke", dependencies=[auth])
    async def revoke_scout():
        await eng.scout_permission.revoke()
        return {"active": False}

    @app.get("/api/scout/lab", dependencies=[auth])
    async def scout_lab(days: int = Query(default=60, ge=1, le=365), day: dt.date | None = None):
        """Recompute the shadow analysis using stored inputs only, independent of page traffic."""
        from ..techniques.scout.form4 import ET
        from ..techniques.scout.lab import report

        end = dt.datetime.now(ET).date()
        start = end - dt.timedelta(days=days - 1)
        if day is not None and not start <= day <= end:
            raise HTTPException(422, "Choose a session inside the comparison window.")
        async with eng.sf() as session:
            # All reads, including the matched cohort, see the same committed generation.
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            settings = getattr(eng, "settings", None)
            enabled = bool(settings and settings.get("techniques.scout.independent_research_enabled") is True)
            result = await report(session, start, end, day, enabled=enabled)
            if settings:
                result["independent"]["discoveryEnabled"] = settings.get("techniques.scout.discovery_enabled") is True
                result["independent"]["paperSelection"] = settings.get("techniques.scout.paper_selection")
            return result

    @app.get("/api/scout/agent", dependencies=[auth])
    async def scout_agent():
        svc = _svc(eng)
        if not getattr(eng, "read_only_preview", False):
            await svc.desk.sync_entries()
            await svc.agent.enrich_cases()
        books = await svc.desk.lanes()
        lanes = [l for l in books if l["lane"].startswith("agent_")]
        paper = next((l for l in books if l["lane"] == "paper"), None)
        pid = str(svc.s("paper_portfolio_id", "") or "")
        account = eng.positions.portfolio(pid) if pid else None
        if getattr(eng, "read_only_preview", False):
            reason = "Broker data is disabled in this local preview"
        elif not svc.s("paper_enabled", False):
            reason = "Paper route off"
        elif not account or account.get("kind") != "paper":
            reason = "Paper account missing or misconfigured"
        elif eng.settings.get("ibkr.paper_portfolio_id" if eng._paired else "ibkr.portfolio_id") != pid:
            reason = "Paper account is not the linked broker account"
        else:
            reason = eng.orders.entry_block(account, "scout") or eng.orders.account_mismatch(pid) or eng.trading_halted(pid) or None
        from ..techniques.scout.protection import protection
        return {"runs": await svc.agent.runs(limit=20), "scorecard": await svc.agent.scorecard(),
                "protection": await protection(svc.desk) if not getattr(eng, "read_only_preview", False) else None,
                "paper": {"lane": paper, "routeWarning": str(reason) if reason else None},
                "readOnlyPreview": bool(getattr(eng, "read_only_preview", False)),
                "alertsEnabled": svc.s("alerts_enabled", False) is True,
                "paired": eng._paired,
                "permission": eng.scout_permission.status(),
                "paperMode": eng.settings.get("trading.paper_mode", "follow"),
                "paperSelection": svc.s("paper_selection", "mirror"),
                "lastPaperSync": eng._gateway_snapshots[eng._paired][0].isoformat()
                    if eng._paired in eng._gateway_snapshots and eng._gateway_snapshots[eng._paired][2]["portfolioId"] == pid else None,
                "limitEnd": svc.s("agent_limit_end", "15:30"),
                "lessons": await svc.agent.lessons(), "lanes": lanes,
                "enabled": bool(svc.s("agent_enabled", True)),
                "schedule": [j for j in eng.scheduler.status() if j["name"].startswith("scout_agent")]}

    @app.get("/api/scout/agent/runs/{run_id}", dependencies=[auth])
    async def scout_agent_run(run_id: str):
        r = await _svc(eng).agent.run(run_id)
        if r is None:
            raise HTTPException(status_code=404, detail="no such run")
        return r

    @app.post("/api/scout/agent/run", dependencies=[auth])
    async def scout_agent_run_now():
        """Run today's agent now (normally 07:30 ET). Idempotent per day and lane; its entries are attempted
        in the usual 10:00-11:30 ET window on the simulated research books."""
        import asyncio
        svc = _svc(eng)
        if not bool(svc.s("agent_enabled", True)):
            raise HTTPException(status_code=400, detail="techniques.scout.agent_enabled is off")
        task = asyncio.create_task(svc.agent.run_day())
        svc.agent.tasks.add(task)
        task.add_done_callback(svc.agent.tasks.discard)
        return {"started": True}
