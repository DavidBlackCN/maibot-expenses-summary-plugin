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
    async def trend(*, metric, **kwargs):
        size = min(n, 50)
        return series(hours, **{f"secret-{i}": {
            "cost": [7, 1], "request": [32 if i == 0 else 0, 1],
            "token": [990 if i == 0 else 0, 20]}[metric] for i in range(size)})
    return NS(token_trend=AsyncMock(return_value=series(hours, request_count=[32,n], total_tokens=[990,20*n])),
              model_trend=AsyncMock(side_effect=trend))


@pytest.mark.asyncio
@pytest.mark.parametrize("n,limited", [(1,False),(49,False),(50,True),(51,True)])
async def test_ceiling(host, n, limited):
    settings = host[0].config.private
    api = sample(n)
    data, = await plugin.collect(api, "today", NOW)
    assert data.calls == n and data.tokens == n * 20 and data.limited is limited
    assert data.cost == min(50, n)
    assert ("小计" in data.summary("元")) == limited
    assert all((r.share is None) == limited for r in plugin.facts(data, settings)[1])
    settings.details = "summary"
    assert plugin.facts(data, settings)[1] == []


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
    api.model_trend.side_effect = None
    api.model_trend.return_value = series([])
    data, = await plugin.collect(api, "today", NOW)
    assert "暂无" in data.summary("元")
    api = sample()
    api.model_trend.side_effect = lambda metric, **kw: series(
        [NOW.replace(hour=0)], A=[{"cost": 0, "request": 2, "token": 40}[metric]])
    data, = await plugin.collect(api, "today", NOW)
    assert "核对单价" in data.summary("元")
    assert data.models[0].calls == 2
    api.model_trend.side_effect = None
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
    p.config.private.unit = "元"
    p.config.private.commentary = True
    usage, = await plugin.collect(sample(), "today", NOW)
    ctx.llm.generate.return_value = {"success": True, "response": raw}
    assert await plugin.comment(ctx, usage, p.config.private) == expected
    assert "secret" not in str(ctx.llm.generate.await_args)
    ctx.llm.generate.side_effect = TimeoutError
    assert await plugin.comment(ctx, usage, p.config.private) == ""


@pytest.mark.asyncio
async def test_tool_requires_scope_and_never_sends(host):
    p, ctx, row = host
    ctx.statistics = NS(local=sample(now=datetime.now()))
    await p.on_load()
    assert len(p.get_components()) == 1
    assert not (await p.private_tool(stream_id=row["session_id"], user_id="10001"))["success"]
    ctx.statistics.local.token_trend.assert_not_called()
    p.config.private.tool = True
    p.config.private.tool_models = False
    p.config.private.tool_sessions = [row["session_id"]]
    p.get_components()
    answer = await p.private_tool(stream_id=row["session_id"])
    assert answer["success"] and "secret" not in answer["content"]
    p.config.private.tool_models = True
    answer = await p.private_tool(stream_id=row["session_id"], model="secret-0")
    assert "secret-0" in answer["content"] and "secret-1" not in answer["content"]
    ctx.api.call.return_value = {"is_admin": False}
    assert not (await p.private_tool(stream_id=row["session_id"]))["success"]
    ctx.send.image.assert_not_called()
    ctx.send.text.assert_not_called()
    ctx.llm.generate.assert_not_called()
    await p.on_unload()


@pytest.mark.asyncio
async def test_daily_same_data_redacted(host):
    p, ctx, _ = host
    ctx.statistics = NS(local=sample())
    p.config.private.commentary = True
    p.config.private.unit = "元"
    ctx.llm.generate.return_value = {"success":True,"response":"花了{费用}"}
    batch = {}
    private = await p.scheduled_card(NOW, False, batch)
    p.config.group.details = "anonymous"
    group = await p.scheduled_card(NOW, True, batch)
    assert "secret" in private.text() and "secret" not in group.text()
    assert private.comment and not group.comment
    ctx.llm.generate.assert_awaited_once()
    ctx.statistics.local.token_trend.assert_awaited_once()
    assert plugin.amount(Decimal("0.0000001"), "元") == "<0.0001 元"

@pytest.mark.asyncio
async def test_cross_metric_keys_zero_cost_and_privacy(host):
    p, ctx, _ = host
    api = sample()

    async def trend(metric, **kw):
        values = {"cost": [0, 2], "request": [1, 1], "token": [10, 30]}[metric]
        result = series([NOW.replace(hour=0)], first=[values[0]], second=[values[1]])
        if metric == "token":
            result["labels_by_key"] = {"first": "paid", "second": "free"}
        else:
            result["labels_by_key"] = {"first": "free", "second": "paid"}
        return result

    api.model_trend.side_effect = trend
    ctx.statistics = NS(local=api)
    p.config.private.unit = "元"
    private = await p.make_card("today", NOW, False, {})
    assert private.value == "2" and private.unit == "元"
    assert private.render("light").count("估算") == 1 and "估算" in private.footer
    assert "paid · 2 元 · 1 次 · 10 Token" in private.text()
    assert "free · 0 元 · 1 次 · 30 Token" in private.text()
    assert "paid" in (await p.make_card("today", NOW, True, {})).text()
    p.config.group.details = "anonymous"
    group = await p.make_card("today", NOW, True, {})
    assert "模型 01" in group.text() and "paid" not in group.render("dark")
    assert group.rows[1].note == "1 次 · 30 Token"
    p.config.group.details = "summary"
    assert not (await p.make_card("today", NOW, True, {})).rows


@pytest.mark.asyncio
async def test_blacklist_tool_explicit_and_scope_separation(host):
    p, ctx, row = host
    ctx.statistics = NS(local=sample(now=datetime.now()))
    ctx.chat.get_all_streams.return_value.append(dict(row, stream_id="group", session_id="group",
                                                     is_group_session=True, group_id="20001"))
    g = p.config.group
    g.details = "anonymous"
    g.enabled = g.tool = g.tool_models = True
    g.list_mode, g.ids = "blacklist", ["20002"]
    p.config.private.tool_sessions = ["test-stream"]
    p.config.private.tool = p.config.private.tool_models = True
    await p.on_load()
    assert len(p.get_components()) == 2
    g.tool_groups = ["20002", "20001"]
    entries = {i["name"]: i for i in p.get_components()}
    assert entries["expenses_summary"]["allowed_session"] == ["qq:20001"]
    assert entries["expenses_summary_private"]["chat_scope"] == "private"
    assert not (await p.expenses_tool(stream_id="test-stream"))["success"]
    assert not (await p.private_tool(stream_id="group"))["success"]
    assert not (await p.expenses_tool(stream_id="group", model="secret-0"))["success"]
    reply = await p.expenses_tool(stream_id="group")
    assert reply["success"] and "secret" not in reply["content"]
    g.ids = ["20001"]
    assert not (await p.expenses_tool(stream_id="group"))["success"]
    await p.on_unload()


@pytest.mark.asyncio
async def test_separate_top_50_cannot_fabricate_zero(host):
    p, _, _ = host
    api = sample(51)
    base = api.model_trend.side_effect

    async def trend(metric, **kw):
        data = await base(metric=metric, **kw)
        if metric == "token":
            data["labels_by_key"]["secret-0"] = "token-only"
        return data

    api.model_trend.side_effect = trend
    data, = await plugin.collect(api, "today", NOW)
    assert data.cost == 50 and data.calls == 51 and data.tokens == 1020
    _, rows, footer = plugin.facts(data, p.config.private)
    assert len(rows) == 8 and "小计" in footer
    _, rows, _ = plugin.facts(data, p.config.private, model="secret-0")
    assert "— Token" in rows[0].note
    _, rows, _ = plugin.facts(data, p.config.private, model="token-only")
    assert rows[0].value == "—" and rows[0].share is None


@pytest.mark.asyncio
async def test_revoked_private_scope_never_returns_another_sessions_data(host):
    p, ctx, row = host
    ctx.statistics = NS(local=sample(now=datetime.now()))
    ctx.chat.get_all_streams.return_value.append(dict(row, session_id="revoked", stream_id="revoked", user_id="10002"))
    p.config.private.tool_sessions = ["test-stream", "revoked"]
    p.config.private.tool = True
    await p.on_load()
    p.get_components()
    assert not (await p.private_tool(stream_id="test-stream"))["success"]
    ctx.statistics.local.token_trend.assert_not_called()
    await p.on_unload()
