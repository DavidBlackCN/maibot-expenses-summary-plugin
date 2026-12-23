from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from conftest import plugin, runtime

NOW = datetime(2026, 12, 23, 13, 40)


def series(times, **values):
    return dict(timestamps=[str(t) for t in times], values_by_key=values, labels_by_key={k:k for k in values})


def sample(n=2, now=NOW):
    hours = [now.replace(hour=0, minute=0) - timedelta(hours=1), now.replace(hour=0, minute=0)]
    return NS(token_trend=AsyncMock(return_value=series(hours, request_count=[32,n], total_tokens=[990,20*n])),
              model_trend=AsyncMock(return_value=series(hours, **{f"secret-{i}":[7,1] for i in range(min(n,50))})))


@pytest.mark.asyncio
@pytest.mark.parametrize("n,limited", [(1,False),(49,False),(50,True),(51,True)])
async def test_ceiling(n, limited):
    api = sample(n)
    data, = await plugin.collect(api, "today", NOW)
    assert data.calls == n and data.tokens == n * 20 and data.limited is limited
    assert data.cost == min(50, n)
    assert ("小计" in data.summary("元")) == limited
    assert all((r.share is None) == limited for r in plugin.facts(data, "元", True)[1])
    assert plugin.facts(data, "元", False)[1] == []


@pytest.mark.asyncio
async def test_calendar_comparison():
    api = sample()
    now, old = await plugin.collect(api, "today", NOW, True)
    assert now.start.hour == 0 and now.end.hour == 13 and now.end.minute == 0
    assert now.start - old.start == timedelta(days=1) and old.calls == 0
    assert "不计算" in plugin.comparison(now, old, "元")
    week, last = await plugin.collect(api, "week", NOW, True)
    assert week.start.weekday() == last.start.weekday() == 0 and week.end - last.end == timedelta(days=7)
    seven, = await plugin.collect(api, "seven_days", NOW)
    assert seven.calls == 32 and seven.end - seven.start == timedelta(days=7)
    yesterday, = await plugin.collect(api, "yesterday", NOW)
    assert yesterday.cost == 14 and yesterday.calls == 32
    with pytest.raises(ValueError):
        await plugin.collect(api, "today", NOW.replace(hour=0), True)


@pytest.mark.asyncio
async def test_empty_invalid_and_zero_are_distinct():
    api = sample()
    api.token_trend.return_value = series([], request_count=[], total_tokens=[])
    api.model_trend.return_value = series([])
    data, = await plugin.collect(api, "today", NOW)
    assert "暂无" in data.summary("元")
    api = sample()
    api.model_trend.return_value = series([NOW.replace(hour=0)], A=[0])
    data, = await plugin.collect(api, "today", NOW)
    assert "核对单价" in data.summary("元")
    for values in ([1,2], [float("nan")], [-1]):
        api.model_trend.return_value = series([NOW.replace(minute=0)], A=values)
        with pytest.raises(ValueError):
            await plugin.collect(api, "today", NOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,expected", [
    ("花了{费用}，共{次数}。", "花了2 元，共2 次。"), ("花了999元。", ""), ("今天少花了{费用}", ""),
    ("<b>{费用}</b>", ""), ("因为你用了{费用}", ""), ("{余额}", "")])
async def test_comment_only_approved_facts(host, raw, expected):
    p, ctx, _ = host
    p.config.report.unit = "元"
    p.config.report.commentary = True
    usage, = await plugin.collect(sample(), "today", NOW)
    ctx.llm.generate.return_value = {"success": True, "response": raw}
    assert await plugin.comment(ctx, usage, p.config.report) == expected
    assert "secret" not in str(ctx.llm.generate.await_args)
    ctx.llm.generate.side_effect = TimeoutError
    assert await plugin.comment(ctx, usage, p.config.report) == ""


@pytest.mark.asyncio
async def test_tool_requires_scope_and_never_sends(host):
    p, ctx, row = host
    ctx.statistics = NS(local=sample(now=datetime.now()))
    await p.on_load()
    assert len(p.get_components()) == 1
    assert not (await p.expenses_tool(stream_id=row["session_id"], user_id="10001"))["success"]
    ctx.statistics.local.token_trend.assert_not_called()
    p.config.report.tool_sessions = [row["session_id"]]
    p.get_components()
    answer = await p.expenses_tool(stream_id=row["session_id"])
    assert answer["success"] and "secret" not in answer["content"]
    p.config.report.tool_models = True
    answer = await p.expenses_tool(stream_id=row["session_id"], model="secret-0")
    assert "secret-0" in answer["content"] and "secret-1" not in answer["content"]
    ctx.api.call.return_value = {"is_admin": False}
    assert not (await p.expenses_tool(stream_id=row["session_id"]))["success"]
    ctx.send.image.assert_not_called()
    ctx.send.text.assert_not_called()
    ctx.llm.generate.assert_not_called()
    await p.on_unload()


@pytest.mark.asyncio
async def test_daily_same_data_redacted(host):
    p, ctx, _ = host
    ctx.statistics = NS(local=sample())
    p.config.report.commentary = True
    p.config.report.unit = "元"
    ctx.llm.generate.return_value = {"success":True,"response":"花了{费用}"}
    batch = {}
    private = await p.scheduled_card(NOW, False, batch)
    group = await p.scheduled_card(NOW, True, batch)
    assert "secret" in private.text() and "secret" not in group.text()
    assert private.comment and not group.comment
    ctx.llm.generate.assert_awaited_once()
    ctx.statistics.local.token_trend.assert_awaited_once()
    assert plugin.amount(Decimal("0.0000001"), "元") == "<0.0001 元"
