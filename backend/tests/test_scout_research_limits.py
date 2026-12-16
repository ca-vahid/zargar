"""Independent review limits and SDK exchanges with test-only HTTP transports."""
import datetime as dt
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from zargar.models import ScoutResearchRun
from zargar.techniques.scout.independent import Reviewer, assess
from zargar.techniques.scout.research_views import research_view

from .test_scout_independent import DAY, NOW, PICK, RATES, Reader, rig, source, verdict  # noqa: F401


@pytest.mark.parametrize("lane", ["claude", "gpt"])
async def test_installed_provider_client_three_turn_contract_without_network(lane):
    import anthropic
    import openai

    seen = []
    is_claude = lane == "claude"

    async def serve(request):
        assert request.url.host == "provider.invalid"
        body = json.loads(request.content)
        assert "internal-only" not in request.content.decode()
        name = body["tools"][0]["name"]
        seen.append(name)
        if name == "record_assessment":
            result = {"decisions": [verdict()]}
        elif len(seen) == 1:
            result = {"requests": [{"ticker": "AAA", "kind": "announcements", "query": "revenue"}]}
        else:
            result = {"requests": [{"ticker": "AAA", "kind": "read", "query": "S1"}]}
        usage = {"input_tokens": 1000, "output_tokens": 100}
        if is_claude:
            assert request.url.path.endswith("/messages")
            return httpx.Response(200, json={
                "id": "msg_mock", "role": "assistant", "type": "message", "model": "model",
                "content": [{"type": "tool_use", "id": "tool_mock", "name": name, "input": result}],
                "stop_reason": "tool_use", "stop_sequence": None, "usage": usage,
            })
        assert request.url.path.endswith("/responses") and body["store"] is False
        return httpx.Response(200, json={
            "id": "resp_mock", "object": "response", "created_at": 1, "status": "completed", "model": "model",
            "output": [{"type": "function_call", "id": "fc_mock", "call_id": "call_mock",
                        "name": name, "arguments": json.dumps(result)}],
            "usage": {**usage, "total_tokens": 1100, "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), trust_env=False) as http:
        factory = anthropic.AsyncAnthropic if is_claude else openai.AsyncOpenAI
        sdk = factory(api_key="fixture", base_url="https://provider.invalid/v1", http_client=http)
        worker = Reviewer(lane, "model", sdk, Reader(), NOW, 1, RATES)
        result, = await worker.review([PICK])
        assert result["verdict"] == "take" and result["citations"] == ["S1", "S2"]
        assert seen == ["investigate", "investigate", "record_assessment"]
        assert worker.cost == pytest.approx(0.018)


@pytest.mark.parametrize(("switch", "value", "reason"), [
    ("independent_research_enabled", False, "disabled"),
    ("agent_claude_enabled", False, "disabled"),
    ("independent_research_budget_usd_day", 0, "budget_limit"),
    ("independent_research_budget_usd_day", 0.05, "budget_limit"),
])
async def test_revocation_or_budget_cut_during_review_prevents_the_next_charge(rig, switch, value, reason):  # noqa: F811
    svc, settings, clients = rig
    settings["agent_gpt_enabled"] = False
    client = clients["claude"]
    first = client.create

    async def after_first_call(**kw):
        answer = await first(**kw)
        settings[switch] = value
        return answer

    client.create = AsyncMock(side_effect=after_first_call)
    await svc.independent.scheduled()
    assert client.create.await_count == 1
    async with svc.engine.sf() as s:
        run = await s.scalar(select(ScoutResearchRun).where(ScoutResearchRun.lane == "claude"))
        assert run.reason == reason and not run.decisions
        assert 0 < run.cost_usd < 1
        if not value:
            assert not run.searches


def test_news_boilerplate_cannot_count_as_independent_reporting():
    row = verdict()
    row["evidence"][1]["quote"] = "Headline only, via Google News"
    docs = [dict(source("filings"), id="S1", ticker="AAA", kind="filings", opened=True,
                 text="Quarterly sales increased 10 percent"),
            dict(source("reporting"), id="S2", ticker="AAA", kind="reporting",
                 text="Headline only, via Google News: AAA announces results")]
    decision, = assess([PICK], [row], docs)
    assert decision["verdict"] == "uncertain" and decision["citations"] == ["S1"]


async def test_interrupted_claim_expires_in_display_without_retry_or_db_write(rig):  # noqa: F811
    svc, _, _ = rig
    now = dt.datetime.now(dt.UTC)
    async with svc.engine.sf() as s:
        run = ScoutResearchRun(id="mock", day=DAY, lane="claude", model="mock", version="independent-v1",
                               status="running", started_at=now - dt.timedelta(minutes=10), shortlist=[PICK])
        s.add(run)
        await s.commit()
        result = await research_view(s, DAY, DAY, DAY, True)
        row, = result["runs"]
        assert row["status"] == "incomplete" and row["reason"] == "interrupted"
        assert run.status == "running" and not s.dirty
        assert result["window"]["lanes"]["claude"]["matched"] == 0
