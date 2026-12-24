"""Model usage report. Only a Command or the daily job can send a message."""
import asyncio
import json
import re
from datetime import datetime
from typing import Literal

from maibot_sdk import Command, Field, PluginConfigBase, Tool

from .finance_runtime import Card, ChatSettings, Plugin, PrivateSettings, ReportPlugin, Row, routes
from .usage import PERIODS, amount, collect, comparison


class Report(ChatSettings):
    unit: Literal["本机计价单位", "元", "美元"] = Field("本机计价单位", json_schema_extra={"label": "模型单价的单位"}, description="只改变显示，不换汇。")
    details: Literal["named", "anonymous", "summary"] = Field("named", json_schema_extra={"label": "财报明细"}, description="named 显示模型名，anonymous 用当期排名代替模型名，summary 只显示汇总。")
    limit: int = Field(8, ge=1, le=12, json_schema_extra={"label": "最多展示的模型数"})
    commentary: bool = Field(False, json_schema_extra={"label": "生成简评"}, description="每份报告额外调用一次模型，仅提供汇总数值。")
    task: str = Field("utils", json_schema_extra={"label": "简评模型任务"}, min_length=1, max_length=80)
    tool: bool = Field(False, json_schema_extra={"label": "启用用量问答"}, description="将整台实例的统计交给聊天模型。变更范围后重新加载插件。")
    tool_models: bool = Field(True, json_schema_extra={"label": "问答包含财报明细"}, description="沿用财报的模型名显示设置。关闭后问答只提供汇总。")


class Private(PrivateSettings, Report):
    __ui_label__ = "私聊"
    tool_sessions: list[str] = Field(default_factory=list, json_schema_extra={"label": "问答的私聊会话 ID"}, description="授权私聊发送 /财报会话 获取，供宿主核对实际会话。")


class Group(Report):
    __ui_label__ = "群聊"
    enabled: bool = Field(False, json_schema_extra={"label": "启用群聊"}, description="获准群的所有成员都能查看整台实例的用量和费用。")
    tool_groups: list[str] = Field(default_factory=list, json_schema_extra={"label": "黑名单模式下开放问答的群号"}, description="宿主要求明确授权工具。白名单模式直接使用名单内群号。")


class ExpensesConfig(PluginConfigBase):
    plugin: Plugin = Field(default_factory=Plugin, title="插件")
    private: Private = Field(default_factory=Private, title="私聊")
    group: Group = Field(default_factory=Group, title="群聊")


async def comment(ctx, usage, settings):
    if not settings.commentary or not usage.reliable:
        return ""
    # No chat, model identifiers, secrets or account data leave the plugin.
    facts = {"calls": usage.calls, "tokens": usage.tokens, "estimated_cost": str(usage.cost)}
    prompt = ("用轻松的中文写一句第一人称财报简评。只能提及以下统计，"
              "用{费用}表示本机估算费用，可用{次数}和{用量}表示请求与Token。"
              "保留占位符，不写数字、币种、比较、原因或建议，不提余额。只输出句子。\n"
              + json.dumps(facts, ensure_ascii=False))
    values = {"{费用}": amount(usage.cost, settings.unit), "{次数}": f"{usage.calls:,} 次",
              "{用量}": f"{usage.tokens:,} Token"}
    try:
        data = await asyncio.wait_for(ctx.llm.generate(prompt, task_name=settings.task, max_tokens=120), 8)
        text = data["response"].strip()
        if data.get("success") is not True or "{费用}" not in text or len(text) > 70:
            return ""
        bare = text
        for key in values:
            bare = bare.replace(key, "")
        if re.search(r"[\d零〇一二三四五六七八九十百千万亿两元￥$%{}<>\r\n]|估算|账单|余额|同比|环比|昨天|因为|涨|降|翻倍|多花|少花", bare):
            return ""
        for key, value in values.items():
            text = text.replace(key, value)
        return text
    except Exception:
        return ""


def model_name(label):
    return re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff._:/+-]", "_", label)[:64]


def facts(usage, settings, *, model=""):
    subtitle = f"{usage.calls:,} 次调用 · {usage.tokens:,} Token"
    rows = []
    notes = []
    if settings.details != "summary":
        ranked = [r for r in usage.ranked() if not model or r.name == model]
        if len(ranked) > settings.limit:
            notes.append(f"共 {len(ranked)} 个模型，列出前 {settings.limit} 个")
        for index, item in enumerate(ranked[:settings.limit], 1):
            name = model_name(item.name) if settings.details == "named" else f"模型 {index:02d}"
            percent = float(100 * item.cost / usage.cost) if usage.reliable and item.cost is not None else None
            calls = "—" if item.calls is None else f"{item.calls:,}"
            tokens = "—" if item.tokens is None else f"{item.tokens:,}"
            value = "—" if item.cost is None else amount(item.cost, settings.unit)
            if settings.unit == "本机计价单位":
                value = value.removesuffix(" 本机计价单位")
            rows.append(Row(name, value, f"{calls} 次 · {tokens} Token",
                            state=f"费用占比 {percent:.1f}%" if percent is not None else "", share=percent))
    if usage.limited:
        notes.append("滚动统计已达 50 个模型，费用仅为小计，缺失项用 — 表示")
    notes.append("费用按本机记录估算，实际以平台账单为准")
    return subtitle, rows, "。".join(notes) + "。"


TOOL = dict(description="只读查询本机模型开销、请求数、Token 和同期变化。不能查个人或单群费用、平台余额。只根据结果回答。",
            platforms=["qq"], parameters={"type": "object", "properties": {
                "period": {"type": "string", "enum": list(PERIODS), "description": "今天、昨日、近七个完整日或本周"},
                "compare": {"type": "boolean", "description": "比较上一对应时段的完整小时"},
                "model": {"type": "string", "description": "可选，查询获准展示的模型用量和费用"},
            }, "additionalProperties": False})


class ExpensesSummaryPlugin(ReportPlugin):
    config_model = ExpensesConfig

    def tool_scope(self, group):
        cfg = self.settings_for(group)
        if not cfg.enabled or not cfg.tool:
            return []
        if group:
            ids = cfg.ids if cfg.list_mode == "whitelist" else cfg.tool_groups
            return sorted({"qq:" + g for g in ids if re.fullmatch(r"[1-9][0-9]{4,19}", g) and cfg.permits(g)})
        return sorted({s for s in cfg.tool_sessions if s and s == s.strip() and not s.isdigit() and not s.startswith("qq:")})

    def get_components(self):
        items = super().get_components()
        self.registered_scopes = {}
        # Host checks the real chat type and session before accepting model-supplied arguments.
        for item in list(items):
            if item["name"] not in ("expenses_summary", "expenses_summary_private"):
                continue
            group = item["name"] == "expenses_summary"
            scope = self.tool_scope(group) if self.get_plugin_config_data() else []
            if scope:
                self.registered_scopes[group] = scope
                item["allowed_session"] = scope.copy()
            else:
                items.remove(item)
        return items

    @Command("expenses", pattern=r"^/(?:expenses|今日财报|昨日财报|七日财报|本周财报|财报会话)$",
             description="查看本机模型调用与费用")
    async def expenses_command(self, **kwargs):
        return await self.handle(kwargs)

    async def command_card(self, text, route):
        if text == "/财报会话" and not route.group:
            return Card("当前授权私聊", "仅供本机配置", "会话 ID", route.stream, "", [],
                        "将此 ID 填入问答的私聊会话名单后重载插件。", text_only=True)
        period = {"/昨日财报": "yesterday", "/七日财报": "seven_days", "/本周财报": "week"}.get(text, "today")
        return await self.make_card(period, datetime.now(), route.group, {})

    async def scheduled_card(self, now, group, cards):
        return await self.make_card("yesterday", now, group, cards)

    async def make_card(self, period, now, group, cache):
        settings = self.settings_for(group)
        if "snapshot" not in cache:
            try:
                cache["snapshot"], = await collect(self.ctx.statistics.local, period, now)
            except Exception:
                cache["snapshot"] = None
        usage = cache["snapshot"]
        title = PERIODS[period] + "模型开销"
        if usage is None:
            return Card(title, "本机统计", "查询未完成", "暂无可靠数据", "请稍后再查", [], "未按零费用计算")
        subtitle, rows, footer = facts(usage, settings)
        note = await comment(self.ctx, usage, settings)
        if usage.calls and usage.cost:
            value = amount(usage.cost, settings.unit).removesuffix(" " + settings.unit)
            return Card(title, usage.period, "明细小计" if usage.limited else "总费用",
                        value, subtitle, rows, footer, note, unit=settings.unit)
        return Card(title, usage.period, "本机记录", usage.summary(settings.unit), subtitle, rows, footer, note)

    @Tool("expenses_summary", chat_scope="group", **TOOL)
    async def expenses_tool(self, **kwargs):
        return await self.answer(True, kwargs)

    @Tool("expenses_summary_private", chat_scope="private", visibility="visible", **TOOL)
    async def private_tool(self, **kwargs):
        return await self.answer(False, kwargs)

    async def answer(self, group, args):
        period, compare, model = args.get("period", "today"), args.get("compare", False), args.get("model", "")
        denied = {"success": False, "error": "此会话未开放用量问答或授权已变更"}
        rev = self.revision
        scopes = self.tool_scope(group)
        if not self.active or not scopes or scopes != getattr(self, "registered_scopes", {}).get(group):
            return denied
        if (not isinstance(period, str) or period not in PERIODS or type(compare) is not bool
                or not isinstance(model, str) or len(model) > 128):
            return {"success": False, "error": "请使用支持的时段与模型名"}
        try:
            available = await routes(self.ctx)
            matches = [r for r in available if r.stream == args.get("stream_id")]
            if len(matches) != 1:
                return denied
            route = matches[0]
            if route.group != group or ("qq:" + route.target if group else route.stream) not in scopes:
                return denied
            if not await self.allowed(route):
                return denied
            settings = self.settings_for(group)
            if not group:
                # Private tool registrations use opaque session IDs. Never keep a revoked
                # session in a shared scope that can request another member's stream.
                for session in scopes:
                    if session == route.stream:
                        continue
                    found = [r for r in available if r.stream == session]
                    if len(found) != 1 or found[0].group or not await self.allowed(found[0]):
                        return denied
            show_models = settings.tool_models and settings.details != "summary"
            if model and (not show_models or settings.details != "named"):
                return {"success": False, "error": "问答未开放模型明细"}
            snapshots = await collect(self.ctx.statistics.local, period, datetime.now(), compare)
            lines = []
            for usage in snapshots:
                display = settings if show_models else settings.model_copy(update={"details": "summary"})
                subtitle, rows, footer = facts(usage, display, model=model)
                lines.append(f"{usage.period} · {usage.summary(settings.unit)} · {subtitle}。{footer}")
                if show_models:
                    lines.extend(f"{r.name} · {r.note} · {r.value}" for r in rows)
                    if model and not rows:
                        lines.append("未找到该模型的用量明细")
            if compare:
                lines.append(comparison(*snapshots, settings.unit))
            if rev != self.revision or not await self.allowed(route) or rev != self.revision:
                return denied
            return {"success": True, "content": "\n".join(lines)}
        except Exception:
            return {"success": False, "error": "没有完整的可比较时段或本机统计不可用，不能按零计算"}


def create_plugin():
    return ExpensesSummaryPlugin()
