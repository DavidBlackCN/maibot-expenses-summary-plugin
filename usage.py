"""Local calendar windows over the SDK's rolling hourly time series."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

PERIODS = {"today": "今日", "yesterday": "昨日", "seven_days": "近七个完整自然日", "week": "本周"}


def bounds(period, now, compare=False):
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = timedelta(days=1)
    start, end, offset = {
        "today": (today, now, day),
        "yesterday": (today - day, today, day),
        "seven_days": (today - 7 * day, today, 7 * day),
        "week": (today - today.weekday() * day, now, 7 * day),
    }[period]
    if compare:
        end = end.replace(minute=0, second=0, microsecond=0)
        if start == end:
            raise ValueError("当前时段还没有完整小时")
    return [(start, end), (start - offset, end - offset)] if compare else [(start, end)]


def amount(value, unit):
    # Round only for display. A small positive cost must not look free.
    if 0 < value < Decimal("0.0001"):
        return "<0.0001 " + unit
    return f"{value:,.4f}".rstrip("0").rstrip(".") + " " + unit


@dataclass(frozen=True)
class ModelUsage:
    name: str
    calls: int | None
    tokens: int | None
    cost: Decimal | None


@dataclass(frozen=True)
class Usage:
    start: datetime
    end: datetime
    calls: int
    tokens: int
    models: list[ModelUsage]
    limited: bool

    @property
    def cost(self):
        return sum((row.cost for row in self.models if row.cost is not None), Decimal(0))

    @property
    def period(self):
        return f"{self.start:%m-%d %H:%M} 至 {self.end:%m-%d %H:%M}"

    @property
    def reliable(self):
        return not self.limited and self.calls > 0 and self.cost > 0

    def summary(self, unit):
        if not self.calls:
            return "暂无调用记录"
        if self.limited:
            return "明细小计 " + amount(self.cost, unit)
        if not self.cost:
            return "记录费用为零，请核对单价"
        return amount(self.cost, unit)

    def ranked(self):
        return sorted(self.models, key=lambda row: (row.cost is None, -(row.cost or 0),
                                                    -(row.tokens or 0), -(row.calls or 0), row.name))


def totals(series, window):
    times, columns = series["timestamps"], series["values_by_key"]
    if not isinstance(times, list) or not isinstance(columns, dict):
        raise ValueError("趋势数据格式异常")
    stamps = [datetime.fromisoformat(t) for t in times]
    if len(set(stamps)) != len(stamps):
        raise ValueError("重复小时")
    active = [i for i, stamp in enumerate(stamps) if window[0] <= stamp < window[1]]
    result = {}
    for key, values in columns.items():
        if not isinstance(values, list) or len(values) != len(stamps):
            raise ValueError("趋势数据不完整")
        points = [Decimal(str(values[i])) for i in active]
        if any(not v.is_finite() or v < 0 for v in points):
            raise ValueError("无效统计值")
        result[key] = sum(points, Decimal(0))
    return result


def by_model(series, window, *, integer=False):
    # The host assigns keys separately for each ranking. Join on the original label.
    result = {}
    for key, value in totals(series, window).items():
        label = series["labels_by_key"][key]
        if not isinstance(label, str) or not label or (integer and int(value) != value):
            raise ValueError("模型统计无效")
        result[label] = result.get(label, 0) + (int(value) if integer else value)
    return result


async def collect(local, period, now, compare=False):
    windows = bounds(period, now, compare)
    days = (now.date() - windows[-1][0].date()).days + 1
    async with asyncio.timeout(8):
        totals_series, costs, requests, tokens = await asyncio.gather(
            local.token_trend(days=days, bucket="hour", group_by=""),
            *(local.model_trend(days=days, bucket="hour", metric=metric, top_models=50)
              for metric in ("cost", "request", "token")),
        )
    # Each metric has its own rolling top 50. Missing values are unknown, not zero.
    limited = any(len(series["values_by_key"]) >= 50 for series in (costs, requests, tokens))
    result = []
    for window in windows:
        counts = totals(totals_series, window)
        count, total = counts["request_count"], counts["total_tokens"]
        if int(count) != count or int(total) != total:
            raise ValueError("调用量无效")
        fees = by_model(costs, window)
        calls = by_model(requests, window, integer=True)
        usage = by_model(tokens, window, integer=True)
        models = [ModelUsage(name, calls.get(name), usage.get(name), fees.get(name))
                  for name in fees.keys() | calls.keys() | usage.keys()
                  if fees.get(name) or calls.get(name) or usage.get(name)]
        if ((models and not count) or (count and not costs["timestamps"])
                or (not limited and (fees.keys() != calls.keys() or fees.keys() != usage.keys()
                                     or sum(calls.values()) != count or sum(usage.values()) != total))):
            raise ValueError("统计尚未同步")
        result.append(Usage(*window, int(count), int(total), models, limited))
    return result


def comparison(current, previous, unit):
    if not current.reliable or not previous.reliable:
        return "费用信息不足，不计算差额"
    diff = current.cost - previous.cost
    if not diff:
        return "与上期持平"
    return ("比上期多 " if diff > 0 else "比上期少 ") + amount(abs(diff), unit)
