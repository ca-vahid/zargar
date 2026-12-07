"""Standing-order routes (2026-11-14). Drafts are created by Claude from the user's plan; ARMING is the user's
click in the UI (the confirm phrase travels with it). Real-money books also need
`execution.standing_orders.allow_live`, which only the user turns on (Settings).

NOTE: no `from __future__ import annotations` - see api/app.py.
"""
from typing import Optional

from fastapi import HTTPException
from pydantic import BaseModel


class StandingOrderSpec(BaseModel):
    portfolioId: str
    symbol: str
    side: str
    qty: Optional[float] = None
    budget: Optional[float] = None
    trigger: str = "now"
    notBefore: Optional[str] = None
    expiresOn: Optional[str] = None
    maxPrice: Optional[float] = None
    minPrice: Optional[float] = None
    slippagePct: Optional[float] = None
    takeProfitPct: Optional[float] = None
    stopLossPct: Optional[float] = None
    note: Optional[str] = None
    repairOf: Optional[str] = None
    spendAll: Optional[bool] = None
    startsOn: Optional[str] = None
    conditions: Optional[dict] = None


class PlanSpec(BaseModel):
    name: str
    orders: list[StandingOrderSpec]


class ArmBody(BaseModel):
    confirm: str


class DelegationSpec(BaseModel):
    portfolioIds: list[str]
    endsAt: str
    maxOrderNotional: float
    maxTotalNotional: float
    note: Optional[str] = None
    confirm: str


def _svc(eng):
    svc = getattr(eng, "standing_orders", None)
    if svc is None:
        raise HTTPException(status_code=503, detail="standing orders not attached")
    return svc


def _spec(o: StandingOrderSpec) -> dict:
    return {k: v for k, v in o.model_dump().items() if v is not None}


def build_standing_routes(app, eng, auth, config) -> None:

    @app.post("/api/standing/{oid}/trade-check", dependencies=[auth])
    async def standing_trade_check(oid: str):
        """Re-run the information-only trade check of an open BUY (e.g. one armed before the check existed)."""
        svc = _svc(eng)
        from ..models import StandingOrder
        async with eng.sf() as session:
            row = await session.get(StandingOrder, oid)
        if row is None or row.side != "BUY":
            raise HTTPException(status_code=404, detail="no such buy")
        svc._spawn_check(row)
        return {"started": True}

    @app.get("/api/trade-check/{symbol}", dependencies=[auth])
    async def trade_check(symbol: str, stopPct: float = 15.0, days: int = 10, band: Optional[float] = None,
                          targetPct: Optional[float] = None, news: bool = True):
        """2026-12-06: the odds of a swing buy before it goes in (Monte Carlo 2y + last-60-day regime, history replay
        of the entry band, headlines, next earnings). Information only - it places and blocks nothing."""
        from ..research.trade_check import run_check
        if not (0 < stopPct < 90) or not (1 <= days <= 60):
            raise HTTPException(status_code=400, detail="stopPct must be in (0, 90) and days in [1, 60]")
        out = await run_check(eng, symbol, stop_pct=stopPct, days=days, band=band, target_pct=targetPct,
                              with_news=news)
        if out.get("error"):
            raise HTTPException(status_code=404, detail=out["error"])
        return out

    @app.get("/api/standing", dependencies=[auth])
    async def standing_list(open_only: bool = False):
        return {"orders": await _svc(eng).list(include_closed=not open_only),
                "allowLive": bool(eng.settings.get("execution.standing_orders.allow_live", False)),
                "delegations": await _svc(eng).delegations()}

    # 2026-11-16: the user's time-boxed go-ahead for Claude to arm plans (created from the Standing orders page)
    @app.post("/api/standing/delegations", dependencies=[auth])
    async def standing_delegate(body: DelegationSpec):
        try:
            return await _svc(eng).create_delegation(body.model_dump(), body.confirm)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/delegations/{did}/revoke", dependencies=[auth])
    async def standing_revoke(did: str):
        try:
            return await _svc(eng).revoke_delegation(did)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing", dependencies=[auth])
    async def standing_create(body: StandingOrderSpec):
        try:
            return await _svc(eng).create(_spec(body))
        except (ValueError, AssertionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/plan", dependencies=[auth])
    async def standing_plan(body: PlanSpec):
        try:
            return await _svc(eng).create_plan(body.name, [_spec(o) for o in body.orders])
        except (ValueError, AssertionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # 2026-11-16: corrected orders for failed user-armed ones - armed at once on the user's original arm, bounded
    @app.post("/api/standing/repair", dependencies=[auth])
    async def standing_repair(body: PlanSpec):
        try:
            return await _svc(eng).repair_plan(body.name, [_spec(o) for o in body.orders])
        except (ValueError, AssertionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/plan/{plan_id}/arm", dependencies=[auth])
    async def standing_plan_arm(plan_id: str, body: ArmBody):
        try:
            return await _svc(eng).arm_plan(plan_id, body.confirm)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/{oid}/arm", dependencies=[auth])
    async def standing_arm(oid: str, body: ArmBody):
        try:
            return await _svc(eng).arm(oid, body.confirm)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/{oid}/disarm", dependencies=[auth])
    async def standing_disarm(oid: str):
        try:
            return await _svc(eng).disarm(oid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/{oid}/cancel", dependencies=[auth])
    async def standing_cancel(oid: str):
        try:
            return await _svc(eng).cancel(oid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/standing/{oid}/preflight", dependencies=[auth])
    async def standing_preflight(oid: str):
        try:
            return await _svc(eng).preflight(oid)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
