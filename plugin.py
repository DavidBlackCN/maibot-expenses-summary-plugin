"""Model usage report. Only a Command or the daily job can send a message."""
import asyncio
import json
import re
from datetime import datetime
from typing import Literal

from maibot_sdk import Command, Field, PluginConfigBase, Tool

from .finance_runtime import Access, Card, Display, Plugin, ReportPlugin, Row, Schedule, routes
from .usage import PERIODS, amount, collect, comparison


class Report(PluginConfigBase):
    __ui_label__ = "财报与问答"
    unit: Literal["本机计价单位", "元", "美元"] = Field("本机计价单位", json_schema_extra={"label": "模型单价的单位"}, description="只改变显示，不换汇。")
    commentary: bool = Field(False, json_schema_extra={"label": "为管理员财报生成简评"}, description="每份报告额外调用一次模型，仅提供汇总数值。")
    task: str = Field("utils", json_schema_extra={"label": "简评模型任务"}, min_length=1, max_length=80)
    groups: list[str] = Field(default_factory=list, json_schema_extra={"label": "可查询本机摘要的 QQ 群号"}, description="群内所有人都能查看本机用量和估算费用。")
    tool_sessions: list[str] = Field(default_factory=list, json_schema_extra={"label": "启用问答的私聊会话 ID"}, description="管理员私聊发送 /财报会话 获取。修改后重新加载插件。")
    group_tool: bool = Field(False, json_schema_extra={"label": "在上述群聊启用摘要问答"}, description="修改后重新加载插件。")
    tool_models: bool = Field(False, json_schema_extra={"label": "问答可见模型名称与费用"}, description="所有获准使用问答的会话都会看到排行榜。")


class Daily(Schedule):
    __ui_label__ = "每日财报"
    group_ids: list[str] = Field(default_factory=list, json_schema_extra={"label": "接收昨日摘要的群号"}, description="还须在摘要授权群中。")


class ExpensesConfig(PluginConfigBase):
    plugin: Plugin = Field(default_factory=Plugin, title="插件")
    access: Access = Field(default_factory=Access, title="管理员")
    report: Report = Field(default_factory=Report, title="财报与问答")
    display: Display = Field(default_factory=Display, title="卡片")
    schedule: Daily = Field(default_factory=Daily, title="每日财报")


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
        if re.search(r"[\d零〇一二三四五六七八九十百千万亿两元￥$%{}<>\r\n]|余额|同比|环比|昨天|因为|涨|降|翻倍|多花|少花", bare):
            return ""
        for key, value in values.items():
            text = text.replace(key, value)
        return text
    except Exception:
        return ""


def model_name(label):
    return re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff._:/+-]", "_", label)[:64]


def facts(usage, unit, details):
    subtitle = f"{usage.calls:,} 次调用 · {usage.tokens:,} Token"
    rows = []
    if details:
        for label, value in usage.ranked()[:8]:
            percent = float(100 * value / usage.cost) if usage.reliable else None
            rows.append(Row(model_name(label), amount(value, unit),
                            state=f"{percent:.1f}%" if percent is not None else "", share=percent))
    footer = "仅含本机记录，实际费用以平台账单为准"
    if usage.limited:
        footer = "滚动窗口达到 50 个模型，费用可能不完整，调用量与 Token 另行统计"
    elif len(usage.costs) > 8 and details:
        footer = "明细仅列前八，估算含其他模型 · " + footer
    return subtitle, rows, footer


class ExpensesSummaryPlugin(ReportPlugin):
    config_model = ExpensesConfig

    def tool_scope(self):
        cfg = self.config.report
        scopes = [s for s in cfg.tool_sessions if s and s == s.strip() and not s.isdigit() and not s.startswith("qq:")]
        if cfg.group_tool:
            scopes.extend("qq:" + g for g in cfg.groups if re.fullmatch(r"[1-9][0-9]{4,19}", g))
        return sorted(set(scopes))

    def get_components(self):
        # The Host checks these against the actual session before merging LLM arguments.
        items = super().get_components()
        self.registered_scope = self.tool_scope() if self.get_plugin_config_data() else []
        for item in list(items):
            if item["name"] == "expenses_summary":
                if not self.registered_scope:
                    items.remove(item)
                else:
                    item["allowed_session"] = self.registered_scope.copy()
        return items

    async def allowed(self, route):
        if route.group:
            return route.target in self.config.report.groups
        return await super().allowed(route)

    @Command("expenses", pattern=r"^/(?:expenses|今日财报|昨日财报|七日财报|本周财报|财报会话)$",
             description="查看本机模型调用与费用")
    async def expenses_command(self, **kwargs):
        return await self.handle(kwargs)

    async def command_card(self, text, route):
        if text == "/财报会话" and not route.group:
            return Card("当前管理员私聊", "仅供本机配置", "会话 ID", route.stream, "", [],
                        "将此 ID 填入问答的私聊会话名单后重载插件。", text_only=True)
        period = {"/昨日财报": "yesterday", "/七日财报": "seven_days", "/本周财报": "week"}.get(text, "today")
        return await self.make_card(period, datetime.now(), route.group, {})

    async def scheduled_card(self, now, group, cards):
        return await self.make_card("yesterday", now, group, cards)

    async def make_card(self, period, now, group, cache):
        settings = self.config.report
        if "snapshot" not in cache:
            try:
                cache["snapshot"], = await collect(self.ctx.statistics.local, period, now)
            except Exception:
                cache["snapshot"] = None
        usage = cache["snapshot"]
        title = PERIODS[period] + "模型开销"
        if usage is None:
            return Card(title, "本机统计", "查询未完成", "暂无可靠数据", "请稍后再查", [], "未按零费用计算")
        subtitle, rows, footer = facts(usage, settings.unit, not group)
        note = "" if group else await comment(self.ctx, usage, settings)
        return Card(title, usage.period, "本机记录", usage.summary(settings.unit), subtitle, rows, footer, note)

    @Tool("expenses_summary", description="只读查询本机模型开销、请求数、Token、费用排名和同期变化。不能查个人或单群费用、平台余额。只根据结果回答，不推测原因。",
          platforms=["qq"], parameters={"type": "object", "properties": {
              "period": {"type": "string", "enum": list(PERIODS), "description": "今天、昨日、近七个完整日或本周"},
              "compare": {"type": "boolean", "description": "比较上一对应时段的完整小时"},
              "model": {"type": "string", "description": "可选，查询指定模型标识的费用"},
          }, "additionalProperties": False})
    async def expenses_tool(self, period="today", compare=False, model="", **kwargs):
        denied = {"success": False, "error": "此会话未开放用量问答或授权已变更"}
        rev = self.revision
        scopes = self.tool_scope()
        if not self.active or not scopes or scopes != getattr(self, "registered_scope", None):
            return denied
        if (not isinstance(period, str) or period not in PERIODS or type(compare) is not bool
                or not isinstance(model, str) or len(model) > 128):
            return {"success": False, "error": "请使用支持的时段与模型名"}
        try:
            matches = [r for r in await routes(self.ctx) if r.stream == kwargs.get("stream_id")]
            if len(matches) != 1:
                return denied
            route = matches[0]
            if ("qq:" + route.target if route.group else route.stream) not in scopes or not await self.allowed(route):
                return denied
            settings = self.config.report
            if model and not settings.tool_models:
                return {"success": False, "error": "问答未开放模型明细"}
            snapshots = await collect(self.ctx.statistics.local, period, datetime.now(), compare)
            lines = ["本机统计，费用按本机配置的单价估算。"]
            for usage in snapshots:
                subtitle, _, footer = facts(usage, settings.unit, settings.tool_models)
                lines.append(f"{usage.period} · {usage.summary(settings.unit)} · {subtitle}。{footer}")
                if settings.tool_models:
                    ranking = [(key, v) for key, v in usage.ranked() if not model or key == model]
                    lines.append("费用明细：" + ("，".join(model_name(k) + " " + amount(v, settings.unit)
                                 for k, v in ranking[:8]) or "无匹配的正费用明细"))
            if compare:
                lines.append(comparison(*snapshots, settings.unit))
            if rev != self.revision or not await self.allowed(route) or rev != self.revision:
                return denied
            return {"success": True, "content": "\n".join(lines)}
        except Exception:
            return {"success": False, "error": "没有完整的可比较时段或本机统计不可用，不能按零计算"}


def create_plugin():
    return ExpensesSummaryPlugin()
