import asyncio
from datetime import datetime
import sqlite3
from unittest.mock import AsyncMock

import pytest

from conftest import runtime

pytestmark = pytest.mark.asyncio
CARD = runtime.Card("调用", "今天", "估算", "3 元", "信息", [runtime.Row("<test>", "¥1")], "范围")


async def test_unknown_cannot_resend(host):
    p, ctx, _ = host
    await p.on_load()
    r, = await runtime.routes(ctx)
    ctx.send.image.side_effect = TimeoutError
    assert await p.deliver(r, CARD, p.revision) == "unknown"
    ctx.send.text.assert_not_awaited()
    assert ctx.render.html2png.await_args.kwargs["allow_network"] is False
    assert "&lt;test&gt;" in ctx.render.html2png.await_args.args[0]
    await p.on_unload()


async def test_render_failure_only_falls_back_before_send(host):
    p, ctx, _ = host
    await p.on_load()
    r, = await runtime.routes(ctx)
    ctx.render.html2png.side_effect = TimeoutError
    ctx.send.text.return_value = {"sent": False}
    assert await p.deliver(r, CARD, p.revision) == "unconfirmed"
    ctx.send.text.assert_awaited_once()
    ctx.send.image.assert_not_awaited()
    await p.on_unload()


async def test_identity_failure_is_closed_and_local_is_explicit(host):
    p, ctx, _ = host
    await p.on_load()
    r, = await runtime.routes(ctx)
    ctx.api.call.side_effect = TimeoutError
    assert not await p.allowed(r)
    p.config.private.admin_only = False
    assert await p.allowed(r)
    await p.on_unload()


async def test_reconfigure_cancels_schedule_and_stale_sends(host):
    p, ctx, _ = host
    await p.on_load()
    r, = await runtime.routes(ctx)
    old = p.revision
    p.config.private.daily = True
    p.config.private.recipients = ["10001"]
    await p.on_config_update("self", {}, "2")
    timer = p.timer
    assert await p.deliver(r, CARD, old) == "blocked"
    await p.on_unload()
    assert timer.done()
    ctx.send.image.assert_not_awaited()


async def test_delivery_ledger_and_concurrency(host):
    p, ctx, _ = host
    await p.on_load()
    p.config.private.recipients = ["10001", "10001"]
    p.config.private.daily = True
    p.scheduled_card = AsyncMock(return_value=CARD)
    now = datetime(2026, 3, 2, 9)
    await p.daily(now.replace(hour=10))
    ctx.send.image.assert_not_awaited()
    ctx.send.image.side_effect = TimeoutError
    await asyncio.gather(p.daily(now), p.daily(now))
    await p.on_unload()
    await p.daily(now)
    p.scheduled_card.assert_awaited_once()
    ctx.send.image.assert_awaited_once()
    db = sqlite3.connect(ctx.paths.data_dir / "delivery.sqlite3")
    try:
        assert db.execute("select state from delivery").fetchall() == [("unknown",)]
    finally:
        db.close()


async def test_no_ambiguous_destination(host):
    p, ctx, row = host
    await p.on_load()
    p.config.private.daily = True
    p.config.private.recipients = ["10001"]
    ctx.chat.get_all_streams.return_value = [row, dict(row, session_id="second", stream_id="second")]
    await p.daily(datetime(2026, 3, 2, 9))
    ctx.send.image.assert_not_awaited()
    await p.on_unload()


async def test_envelope_must_match_actual_message_and_session(host):
    p, ctx, row = host
    msg = dict(message_id="m", platform="qq", session_id=row["session_id"], account_id=row["account_id"],
               message_info={"user_info": {"user_id": row["user_id"]}}, processed_plain_text="/test")
    args = dict(message=msg, stream_id="test-stream", platform="qq", user_id="10001", text="/test")
    assert (await runtime.command_route(ctx, args)).target == "10001"
    for key in ("user_id", "stream_id", "text", "group_id", "platform"):
        assert await runtime.command_route(ctx, dict(args, **{key: "wrong"})) is None
    assert not (await runtime.command_route(ctx, dict(args, message=dict(msg, account_id="other"))))

@pytest.mark.parametrize("group", [True, False])
async def test_independent_lists(host, group):
    p, ctx, _ = host
    cfg = p.settings_for(group)
    cfg.enabled = True
    r = runtime.Route("test", "123456789", None, group, "10001")
    cfg.ids = []
    assert not await p.allowed(r)
    cfg.list_mode = "blacklist"
    assert await p.allowed(r)
    cfg.ids = ["10001"]
    assert not await p.allowed(r)
    cfg.list_mode = "whitelist"
    assert await p.allowed(r)
    cfg.enabled = False
    assert not await p.allowed(r)
    with pytest.raises(ValueError):
        cfg.ids = ["10001,10002"]
    if group:
        ctx.api.call.assert_not_awaited()


async def test_daily_separate_times_formats_and_explicit_targets(host):
    p, ctx, row = host
    ctx.chat.get_all_streams.return_value += [
        dict(row, session_id=name, stream_id=name, is_group_session=True, group_id=target)
        for name, target in (("public", "10002"), ("excluded", "10003"), ("other", "10004"))]
    cfg = p.config.group
    cfg.enabled = cfg.daily = p.config.private.daily = True
    cfg.list_mode, cfg.ids = "blacklist", ["10003"]
    cfg.recipients, cfg.time, cfg.mode = ["10002", "10003"], "11:00", "text"
    p.config.private.recipients = ["10001"]
    p.scheduled_card = AsyncMock(return_value=CARD)
    await p.on_load()
    await p.daily(datetime(2026, 3, 2, 9))
    ctx.send.image.assert_awaited_once_with("aGVsbG8=", "test-stream", return_details=True)
    ctx.send.text.assert_not_awaited()
    await p.daily(datetime(2026, 3, 2, 11))
    ctx.send.text.assert_awaited_once_with(CARD.text(), "public", return_details=True)
    await p.on_unload()
