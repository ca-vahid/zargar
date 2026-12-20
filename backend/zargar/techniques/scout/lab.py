"""Session and cohort read model for Scout's Research Lab. No side effects or external reads."""
import datetime as dt

from sqlalchemy import select, union
from sqlalchemy.ext.asyncio import AsyncSession

from ...models import ScoutAgentRun, ScoutCandidate, ScoutEntry, ScoutResearchRun
from . import lab_skills, outcomes
from .lab_metrics import comparison
from .research_views import research_view


async def report(session: AsyncSession, start: dt.date, end: dt.date, selected: dt.date | None, *,
                 enabled: bool = False) -> dict:
    run, pick = ScoutAgentRun, ScoutCandidate
    lanes = ("claude", "gpt")
    lo, hi = start.isoformat(), end.isoformat()
    days = union(
        select(run.day.label("day")).where(run.lane.in_(lanes), run.day.between(lo, hi)),
        select(pick.signal_date.label("day")).where(pick.kind == "agent_screen", pick.signal_date.between(lo, hi)),
        select(ScoutResearchRun.day.label("day")).where(ScoutResearchRun.day.between(lo, hi)),
        select(ScoutEntry.entry_date.label("day")).where(ScoutEntry.book == "paper",
                                                         ScoutEntry.entry_date.between(lo, hi)),
    ).subquery()
    available = list((await session.scalars(select(days.c.day).order_by(days.c.day.desc()))).all())
    # Keep screen-only dates selectable while making model activity easy to locate.
    model_days = list((await session.scalars(select(run.day).where(
        run.lane.in_(lanes), run.day.between(lo, hi), run.proposals[0].is_not(None)
    ).distinct().order_by(run.day.desc()))).all())
    chosen = selected.isoformat() if selected else next(iter(available), None)
    research = {"version": lab_skills.VERSION, "runs": [], "candidates": [], "notes": []}
    if chosen:
        runs = (await session.scalars(select(run).where(run.day == chosen, run.lane.in_(lanes))
                                       .order_by(run.lane))).all()
        picks = (await session.scalars(select(pick).where(pick.signal_date == chosen, pick.kind == "agent_screen")
                                        .order_by(pick.ticker, pick.id))).all()
        research = replay(dt.date.fromisoformat(chosen), runs, picks)
    independent = await research_view(session, lo, hi, chosen, enabled)
    independent["followups"] = await outcomes.followups(session, independent, research)
    independent["exitStudy"] = await outcomes.exits(session, lo, hi, chosen)
    independent["tipSources"] = await outcomes.tips(session, lo, hi)
    return {"day": chosen, "days": (end - start).days + 1, "start": lo, "end": hi, "sessions": available,
            "modelSessions": model_days,
            "metrics": await comparison(session, lo, hi), "research": research,
            "independent": independent}


def replay(day, runs, picks):
    candidates, metadata, notes = [], [], []
    legacy, changed = 0, 0
    for r in runs:
        metadata.append({"lane": r.lane, "status": r.status, "model": r.model,
                         "promptVersion": r.prompt_version, "costUsd": lab_skills._number(r.cost_usd),
                         "toolCalls": r.tool_calls})
        if r.status not in ("ok", "no_trade"):
            notes.append(f"{r.lane.upper()} recorded {r.status}. Coverage may be incomplete.")
        for i, rec in enumerate(lab_skills._items(r.proposals)):
            candidate = lab_skills.evaluate(day, r.lane, f"{r.id}:{i}", rec, r.transcript, r.screen)
            # Keep follow-up metadata outside the historic replay digest.
            candidates.append({**candidate, "decisionCutoff": rec.get("cutoff")})
            receipt = rec.get("lab")
            if not isinstance(receipt, dict):
                legacy += 1
            elif receipt != lab_skills.receipt(candidate):
                changed += 1
    for p in picks:
        record = {"ticker": p.ticker, "screenRank": lab_skills._obj(p.evidence).get("screenRank"),
                  "plan": lab_skills._obj(p.config).get("plan")}
        candidates.append(lab_skills.evaluate(day, "screen", p.id, record, [], []))
    if legacy:
        notes.append(f"{legacy} older proposal(s) have no saved Lab result. Replay uses the retained evidence only.")
    if changed:
        notes.append(f"{changed} replay result(s) differ from the saved version or digest. Review the inputs and rules.")
    present = {r.lane for r in runs}
    for lane in ("claude", "gpt"):
        if lane not in present:
            notes.append(f"No {lane.upper()} run was recorded for this session.")
    if candidates:
        notes.append("Supported means the evidence checks passed. Source publication times and trade outcomes "
                     "are not established by this verdict. Trade Check and daily replay are informational.")
    return {"version": lab_skills.VERSION, "runs": metadata, "candidates": candidates, "notes": notes}
