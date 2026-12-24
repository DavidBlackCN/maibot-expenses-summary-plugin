"""Shared MaiTogether presentation and delivery contract. Each plugin ships its own copy."""
import asyncio
import html
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from maibot_sdk import Field, MaiBotPlugin, PluginConfigBase


class Plugin(PluginConfigBase):
    __ui_label__ = "插件"
    enabled: bool = Field(True, json_schema_extra={"label": "启用插件"})
    config_version: str = Field("2.1.0", json_schema_extra={"label": "配置版本", "disabled": True})


class ChatSettings(PluginConfigBase):
    enabled: bool = Field(False, json_schema_extra={"label": "启用此类会话"})
    list_mode: Literal["whitelist", "blacklist"] = Field("whitelist", json_schema_extra={"label": "名单模式"}, description="whitelist 只允许名单内的会话，blacklist 允许名单外的会话。空黑名单允许全部。")
    ids: list[str] = Field(default_factory=list, json_schema_extra={"label": "名单 ID"}, description="私聊填 QQ 号，群聊填群号。每项填一个数字 ID，空白名单不放行。")
    mode: Literal["image", "text"] = Field("image", json_schema_extra={"label": "发送格式"}, description="图片渲染失败时发送同一份文字。")
    theme: Literal["light", "dark"] = Field("light", json_schema_extra={"label": "图片主题"})
    daily: bool = Field(False, json_schema_extra={"label": "每日发送"})
    time: str = Field("09:00", json_schema_extra={"label": "宿主本地时间"}, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    recipients: list[str] = Field(default_factory=list, json_schema_extra={"label": "每日接收 ID"}, description="仅向明确指定且通过名单检查的已有会话发送，留空不发送。")

    @field_validator("ids", "recipients")
    @classmethod
    def validate_ids(cls, ids):
        if any(not re.fullmatch(r"[1-9][0-9]{4,19}", value) for value in ids):
            raise ValueError("请逐项填写有效的 QQ 号或群号")
        return ids

    def permits(self, target):
        return self.enabled and ((target in self.ids) == (self.list_mode == "whitelist"))


class PrivateSettings(ChatSettings):
    __ui_label__ = "私聊"
    enabled: bool = Field(True, json_schema_extra={"label": "启用私聊"})
    admin_only: bool = Field(True, json_schema_extra={"label": "额外要求 MaiIdentity 管理员身份"}, description="仍须通过名单。独立安装时可关闭此项，仅使用名单。")


@dataclass(frozen=True)
class Route:
    stream: str
    account: str
    scope: str | None
    group: bool
    target: str


async def routes(ctx):
    rows = await asyncio.wait_for(ctx.chat.get_all_streams(platform="qq"), 3)
    if not isinstance(rows, list):
        raise ValueError("无法核对会话")
    result = []
    for row in rows:
        if not isinstance(row, dict) or row.get("platform") != "qq":
            continue
        stream, account = row.get("session_id"), row.get("account_id")
        group, scope = row.get("is_group_session"), row.get("scope")
        target = row.get("group_id" if group else "user_id")
        if not stream or row.get("stream_id") != stream or type(group) is not bool:
            continue
        if not all(isinstance(v, str) and re.fullmatch(r"[1-9][0-9]{4,19}", v) for v in (target, account)):
            continue
        if scope is not None and (not isinstance(scope, str) or not scope.strip() or "*" in scope):
            continue
        if not group and (row.get("group_id") or target == account):
            continue
        result.append(Route(stream, account, scope, group, target))
    return result


async def command_route(ctx, args):
    """The native Command envelope must agree with the message and the Host session."""
    msg = args.get("message")
    if not isinstance(msg, dict) or not msg.get("message_id"):
        return None
    info = msg.get("message_info") or {}
    actor = (info.get("user_info") or {}).get("user_id")
    group = (info.get("group_info") or {}).get("group_id") or ""
    if (not actor or actor != args.get("user_id") or msg.get("platform") != "qq"
            or args.get("platform") != "qq" or msg.get("session_id") != args.get("stream_id")
            or group != (args.get("group_id") or "") or msg.get("processed_plain_text") != args.get("text")):
        return None
    try:
        matches = [r for r in await routes(ctx) if r.stream == args.get("stream_id")]
    except Exception:
        return None
    if len(matches) != 1:
        return None
    r = matches[0]
    if (r.account != msg.get("account_id") or r.scope != msg.get("scope")
            or r.group != bool(group) or r.target != (group or actor) or actor == r.account):
        return None
    return r


async def is_admin(ctx, route):
    if route.group:
        return False
    try:
        answer = await asyncio.wait_for(ctx.api.call(
            "davidblackcn.maibot-maiidentity-plugin.is_admin", version="1",
            account_id=route.target, bot_account_id=route.account, route_scope=route.scope,
            stream_id=route.stream), 3)
        return isinstance(answer, dict) and answer.get("is_admin") is True
    except Exception:
        return False


@dataclass(frozen=True)
class Row:
    name: str
    value: str
    note: str = ""
    state: str = ""
    tone: str = ""
    share: float | None = None


@dataclass(frozen=True)
class Card:
    title: str
    period: str
    caption: str
    value: str
    subtitle: str
    rows: list[Row]
    footer: str
    comment: str = ""
    text_only: bool = False
    unit: str = ""

    def text(self):
        lines = [self.title, self.period, f"{self.caption}  {self.value} {self.unit}".rstrip(), self.subtitle, self.comment]
        for r in self.rows:
            lines.append(" · ".join(x for x in (r.name, r.value, r.note, r.state) if x))
        return "\n".join(x for x in [*lines, self.footer] if x)

    def render(self, theme):
        esc = html.escape
        parts = []
        for r in self.rows:
            bar = "" if r.share is None else f'<div class="bar"><i style="width:{max(0,min(r.share,100)):.2f}%"></i></div>'
            details = (f'<div class="line small"><span>{esc(r.note)}</span><span class="{esc(r.tone)}">{esc(r.state)}</span></div>'
                       if r.note or r.state else "")
            parts.append(f'<section><div class="line"><b>{esc(r.name)}</b><strong>{esc(r.value)}</strong></div>{details}{bar}</section>')
        note = f'<p>{esc(self.comment)}</p>' if self.comment else ""
        unit = f'<span class="small">{esc(self.unit)}</span>' if self.unit else ""
        return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><style>{CSS}</style>
<body class="{esc(theme)}"><article id="card"><header><i></i>MaiTogether</header>
<h1>{esc(self.title)}</h1><div class="small">{esc(self.period)}</div>
<div class="summary"><div class="small">{esc(self.caption)}</div><div class="amount">{esc(self.value)}{unit}</div>
{esc(self.subtitle)}</div>{note}{''.join(parts)}<footer>{esc(self.footer)}</footer></article></body></html>"""


CSS = """
*{box-sizing:border-box}body{margin:0;--paper:#fff;--ink:#192127;--muted:#52696e;--edge:#dce5e6;
--soft:#f5f8f8;--brand:#df7106;--good:#177257;--warn:#9b4a06;--bad:#b03731}
.dark{--paper:#1b1816;--ink:#f9f6f3;--muted:#c1b7ae;--edge:#40372f;--soft:#26211d;
--good:#6bdbaf;--warn:#ffb570;--bad:#ff958d}
article{width:640px;padding:30px;background:var(--paper);color:var(--ink);font:20px/1.46 system-ui,
"Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
header{font-weight:650;font-size:18px;display:flex;align-items:center;gap:9px}
header i{background:var(--brand);width:19px;height:19px;border-radius:5px 14px;transform:rotate(-12deg)}
h1{margin:16px 0 0;font-size:30px}.small,footer{font-size:17px;color:var(--muted)}
.summary{padding:16px 22px;background:var(--soft);border-radius:12px;margin:20px 0}
.amount{font-size:38px;font-weight:700;line-height:1.35;margin:4px 0}
.amount span{margin-left:9px;font-weight:500}p{border-left:4px solid var(--brand);padding-left:14px}section,footer{border-top:1px solid var(--edge);padding:13px 0}
.line{display:flex;justify-content:space-between;gap:14px}.line>*{min-width:0}.line>:last-child{text-align:right}
strong{flex-shrink:0;max-width:60%}.bar{height:7px;border-radius:4px;background:var(--soft);overflow:hidden;margin-top:9px}
.bar i{display:block;height:100%;background:var(--brand)}footer{padding-bottom:0}
.good{color:var(--good)}.warn{color:var(--warn)}.bad{color:var(--bad)}
"""


def record(directory, day, stream, state):
    """Persist a claim before sending. A crash leaves an unknown outcome, never a retry."""
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path / "delivery.sqlite3", timeout=2)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS delivery(day TEXT,stream TEXT,state TEXT,PRIMARY KEY(day,stream))")
            if state == "unknown":
                return db.execute("INSERT OR IGNORE INTO delivery VALUES(?,?,?)", (day, stream, state)).rowcount == 1
            db.execute("UPDATE delivery SET state=? WHERE day=? AND stream=?", (state, day, stream))
    finally:
        db.close()


class ReportPlugin(MaiBotPlugin):
    active = False
    timer = None
    revision = 0

    async def on_load(self):
        self.revision += 1
        self.active = self.config.plugin.enabled
        if self.active and any(s.enabled and s.daily and s.recipients for s in (self.config.private, self.config.group)):
            self.timer = asyncio.create_task(self._loop())

    async def on_unload(self):
        self.active = False
        self.revision += 1
        if self.timer:
            self.timer.cancel()
            await asyncio.gather(self.timer, return_exceptions=True)
            self.timer = None

    async def on_config_update(self, scope, config_data, version):
        if scope == "self":
            await self.on_unload()
            await self.on_load()

    def settings_for(self, group):
        return self.config.group if group else self.config.private

    async def allowed(self, route):
        cfg = self.settings_for(route.group)
        if not cfg.permits(route.target):
            return False
        return route.group or not cfg.admin_only or await is_admin(self.ctx, route)

    async def _loop(self):
        while True:
            now = datetime.now()
            try:
                await self.daily(now)
            except Exception as exc:
                self.ctx.logger.warning("每日发送未完成 %s", type(exc).__name__)
            await asyncio.sleep(max(1, 60 - datetime.now().second))

    async def daily(self, now):
        rev = self.revision
        due = [(group, cfg.recipients) for group in (False, True)
               if (cfg := self.settings_for(group)).enabled and cfg.daily and cfg.recipients
               and now.strftime("%H:%M") == cfg.time]
        if not self.active or not due:
            return
        available = await routes(self.ctx)
        cards = {}
        for group, ids in due:
            for target in dict.fromkeys(ids):
                matches = [r for r in available if r.target == target and r.group == group]
                if len(matches) != 1 or not await self.allowed(matches[0]):
                    continue
                route = matches[0]
                day = now.date().isoformat()
                if rev != self.revision or not await asyncio.to_thread(record, self.ctx.paths.data_dir, day, route.stream, "unknown"):
                    continue
                if group not in cards:
                    cards[group] = await self.scheduled_card(now, group, cards)
                state = await self.deliver(route, cards[group], rev)
                await asyncio.to_thread(record, self.ctx.paths.data_dir, day, route.stream, state)

    async def deliver(self, route, card, rev):
        image = None
        display = self.settings_for(route.group)
        if display.mode == "image" and len(card.rows) <= 12 and not card.text_only:
            try:
                result = await asyncio.wait_for(self.ctx.render.html2png(
                    card.render(display.theme), selector="#card",
                    viewport={"width": 640, "height": 800}, device_scale_factor=2, allow_network=False), 12)
                image = result["image_base64"]
            except Exception:
                self.ctx.logger.warning("图片生成失败，改发文字")
        if not self.active or rev != self.revision or not await self.allowed(route) or rev != self.revision:
            return "blocked"
        try:
            send = self.ctx.send
            result = await (send.image(image, route.stream, return_details=True) if image
                            else send.text(card.text(), route.stream, return_details=True))
        except Exception:
            return "unknown"
        if isinstance(result, dict):
            result = result.get("sent")
        return "sent" if result is True else "unconfirmed" if result is False else "unknown"

    async def handle(self, args):
        rev = self.revision
        route = await command_route(self.ctx, args) if self.active else None
        if not route or not await self.allowed(route) or rev != self.revision:
            return True, "此会话未获授权", True
        if route.group and args.get("text") == "/财报会话":
            return True, "只在授权私聊显示会话信息", True
        try:
            card = await self.command_card(args["text"], route)
            state = await self.deliver(route, card, rev)
            return True, "已发送" if state == "sent" else "未确认送达", True
        except Exception as exc:
            self.ctx.logger.warning("查询未完成 %s", type(exc).__name__)
            return True, "查询未完成", True
