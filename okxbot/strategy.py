"""Validated strategy definitions and a shared closed-candle signal engine."""

from bisect import bisect_right
from dataclasses import dataclass
from math import isfinite, sqrt
from operator import mul
import re
from typing import Optional


class UserError(Exception):
    """A problem the interface can explain to the trader."""


HOUR = 3_600_000
DAY = 24 * HOUR
SHANGHAI_OFFSET = 8 * HOUR
BARS = {
    "1m": (60_000, "1 分钟"), "5m": (300_000, "5 分钟"),
    "15m": (900_000, "15 分钟"), "30m": (1_800_000, "30 分钟"),
    "1H": (HOUR, "1 小时"), "4H": (4 * HOUR, "4 小时"), "1D": (DAY, "1 日"),
}
OPERATORS = {"cross_up": "上穿", "cross_down": "下穿", "gt": "高于", "lt": "低于"}
LEGACY_INDICATORS = ("EMA", "SMA", "RSI")
MACD_KINDS = ("MACD", "MACD_SIGNAL", "MACD_HIST")
BOLL_KINDS = ("BOLL_UPPER", "BOLL_MIDDLE", "BOLL_LOWER")
ADVANCED_INDICATORS = (*MACD_KINDS, *BOLL_KINDS, "ATR", "VOLUME", "VOLUME_SMA")
INDICATORS = (*LEGACY_INDICATORS, *ADVANCED_INDICATORS)
SIGNAL_MODEL = "rolling-indicators-v1"
ADVANCED_SIGNAL_MODEL = "advanced-closed-bars-v1"
EXAMPLE_ID = "btc-example-v1"
EXAMPLE = {
    "name": "BTC 双均线趋势",
    "pair": "BTC-USDT",
    "bar": "1H",
    "buy": {"match": "all", "rules": [
        {"left": {"kind": "EMA", "period": 20}, "op": "cross_up", "right": {"kind": "EMA", "period": 60}},
    ]},
    "sell": {"match": "all", "rules": [
        {"left": {"kind": "EMA", "period": 20}, "op": "cross_down", "right": {"kind": "EMA", "period": 60}},
    ]},
    "size_pct": 30.0,
    "stop_gain": 8.0,
    "stop_loss": 4.0,
}


@dataclass(frozen=True)
class Candle:
    ts: int
    open: float
    high: float
    low: float
    close: float
    volume: Optional[float] = None

    def row(self):
        return [self.ts, self.open, self.high, self.low, self.close]


@dataclass(frozen=True)
class Signal:
    side: str
    rules: list


def boundary(ts, step):
    return (ts + SHANGHAI_OFFSET) // step * step - SHANGHAI_OFFSET


def number(value, label, low, high):
    if isinstance(value, bool):
        raise UserError(f"{label}必须是数字。")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UserError(f"请填写有效的{label}。") from exc
    if not isfinite(result) or not low <= result <= high:
        raise UserError(f"{label}应在 {low:g} 至 {high:g} 之间。")
    return result


def indicator_period(value, label="指标周期"):
    period = number(value, label, 2, 200)
    if int(period) != period:
        raise UserError(f"{label}必须为整数。")
    return int(period)


def validate_operand(raw, allow_constant):
    if not isinstance(raw, dict):
        raise UserError("请选择条件两侧的指标。")
    kind = raw.get("kind")
    if kind == "constant" and allow_constant:
        if raw.get("bar") is not None or raw.get("multiplier") is not None:
            raise UserError("固定数值无需设置 K 线周期或倍数。")
        return {"kind": kind, "value": number(raw.get("value"), "比较数值", -1e12, 1e12)}
    if kind not in (*INDICATORS, "close"):
        raise UserError("请选择收盘价、受支持的指标，或在右侧填写固定数值。")
    operand = {"kind": kind}
    bar = raw.get("bar")
    if bar is not None:
        if not isinstance(bar, str) or bar not in BARS:
            raise UserError("请选择有效的确认 K 线周期，或留空使用主周期。")
        operand["bar"] = bar
    if raw.get("multiplier") is not None:
        multiplier = number(raw["multiplier"], "指标倍数", 0.000001, 1000000)
        if multiplier != 1:
            operand["multiplier"] = multiplier

    def field(key, default):
        value = raw.get(key)
        return default if value is None else value

    if kind in MACD_KINDS:
        for key, label, default in (("fast_period", "MACD 快线周期", 12), ("slow_period", "MACD 慢线周期", 26),
                                    ("signal_period", "MACD 信号线周期", 9)):
            operand[key] = indicator_period(field(key, default), label)
        if operand["fast_period"] >= operand["slow_period"]:
            raise UserError("MACD 快线周期必须小于慢线周期。")
    elif kind in BOLL_KINDS:
        operand["period"] = indicator_period(field("period", 20))
        operand["stddev"] = number(field("stddev", 2), "布林带标准差倍数", 0.01, 20)
    elif kind == "ATR":
        operand["period"] = indicator_period(field("period", 14))
    elif kind == "VOLUME_SMA":
        operand["period"] = indicator_period(field("period", 20))
    elif kind in LEGACY_INDICATORS:
        operand["period"] = indicator_period(raw.get("period"))
    return operand


def validate_group(raw, label):
    if not isinstance(raw, dict) or raw.get("match") not in ("all", "any"):
        raise UserError(f"请选择{label}的条件组合。")
    rules = raw.get("rules")
    if not isinstance(rules, list) or not 1 <= len(rules) <= 8:
        raise UserError(f"{label}需要 1 至 8 条条件。")
    clean = []
    for rule in rules:
        if not isinstance(rule, dict) or not isinstance(rule.get("op"), str) or rule["op"] not in OPERATORS:
            raise UserError("请选择上穿、下穿、高于或低于。")
        clean.append({
            "left": validate_operand(rule.get("left"), False),
            "op": rule["op"],
            "right": validate_operand(rule.get("right"), True),
        })
    return {"match": raw["match"], "rules": clean}


def spot_pair(value):
    pair = str(value).strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{1,16}-[A-Z0-9]{1,16}", pair) or pair.split("-")[0] == pair.split("-")[1]:
        raise UserError("请输入现货交易对，例如 BTC-USDT。")
    return pair


def validate_strategy_rules(raw):
    if not isinstance(raw, dict):
        raise UserError("策略格式有误。")
    name = str(raw.get("name", "")).strip()
    if not 1 <= len(name) <= 48:
        raise UserError("策略名称需要 1 至 48 个字符。")
    result = {
        "name": name,
        "buy": validate_group(raw.get("buy"), "买入条件"),
        "sell": validate_group(raw.get("sell"), "卖出条件"),
        "size_pct": number(raw.get("size_pct"), "开仓比例（%）", 0.01, 100),
        "stop_gain": number(raw.get("stop_gain"), "止盈（%）", 0, 1000),
        "stop_loss": number(raw.get("stop_loss"), "止损（%）", 0, 100),
    }
    if raw.get("short_open") is not None or raw.get("short_close") is not None:
        result["short_open"] = validate_group(raw.get("short_open"), "开空条件")
        result["short_close"] = validate_group(raw.get("short_close"), "平空条件")
    return result


def validate_strategy(raw):
    rules = validate_strategy_rules(raw)
    if requires_research(rules):
        raise UserError("这组指标或多周期规则仅支持研究回测，请在对话回测中使用。")
    pair = spot_pair(raw.get("pair", ""))
    bar = raw.get("bar")
    if not isinstance(bar, str) or bar not in BARS:
        raise UserError("请选择 K 线周期。")
    return dict(rules, pair=pair, bar=bar)


def operand_label(operand):
    kind = operand["kind"]
    if kind == "constant":
        return f"{operand['value']:g}"
    if kind == "close":
        label = "收盘价"
    elif kind in MACD_KINDS:
        line = {"MACD": "MACD 主线", "MACD_SIGNAL": "MACD 信号线", "MACD_HIST": "MACD 柱"}
        label = f"{line[kind]}({operand.get('fast_period', 12)},{operand.get('slow_period', 26)},{operand.get('signal_period', 9)})"
    elif kind in BOLL_KINDS:
        band = {"BOLL_UPPER": "上轨", "BOLL_MIDDLE": "中轨", "BOLL_LOWER": "下轨"}
        label = f"布林带{band[kind]}({operand.get('period', 20)},{operand.get('stddev', 2):g})"
    elif kind == "VOLUME":
        label = "成交量"
    elif kind == "VOLUME_SMA":
        label = f"成交量均线{operand.get('period', 20)}"
    else:
        label = f"{kind}{operand.get('period', 14)}"
    if operand.get("bar"):
        label = f"{BARS[operand['bar']][1]} {label}"
    if operand.get("multiplier", 1) != 1:
        label = f"{label} × {operand['multiplier']:g}"
    return label


def rule_label(rule):
    return f"{operand_label(rule['left'])} {OPERATORS[rule['op']]} {operand_label(rule['right'])}"


def describe_rules(strategy):
    def group_label(group):
        separator = " 且 " if group["match"] == "all" else " 或 "
        return separator.join(map(rule_label, group["rules"]))

    exits = [
        f"{label} {strategy[key]:g}%"
        for key, label in (("stop_gain", "止盈"), ("stop_loss", "止损"))
        if strategy[key]
    ]
    protection = f"，{'、'.join(exits)}" if exits else ""
    summary = (
        f"{group_label(strategy['buy'])}则买入，{group_label(strategy['sell'])}则卖出，"
        f"开仓使用可用资金的 {strategy['size_pct']:g}%{protection}。"
    )
    if "short_open" in strategy:
        summary += f" 开空条件为{group_label(strategy['short_open'])}，平空条件为{group_label(strategy['short_close'])}。"
    return summary


def description(strategy):
    return f"{strategy['pair']} {BARS[strategy['bar']][1]}K 线收盘时，{describe_rules(strategy)}"


def operands(strategy):
    for direction in ("buy", "sell", "short_open", "short_close"):
        if direction in strategy:
            for rule in strategy[direction]["rules"]:
                yield rule["left"]
                yield rule["right"]


def requires_research(strategy):
    return any(operand["kind"] in ADVANCED_INDICATORS or operand.get("bar") is not None
               or operand.get("multiplier", 1) != 1
               or (operand["kind"] == "constant" and operand["value"] < 0)
               for operand in operands(strategy))


def confirmation_bars(strategy):
    """Check explicit timeframes once the user has chosen the main timeframe."""
    base = strategy.get("bar")
    selected = {operand["bar"] for operand in operands(strategy) if operand.get("bar") and operand["bar"] != base}
    if selected and (base not in BARS or any(bar not in BARS for bar in selected)):
        raise UserError("请选择有效的主周期和确认周期。")
    for bar in selected:
        step = BARS[base][0]
        if BARS[bar][0] < step or BARS[bar][0] % step:
            raise UserError(f"主周期必须等于或短于确认周期（{BARS[bar][1]}），并能整除该周期。请调整右侧 K 线周期。")
    return sorted(selected, key=lambda bar: BARS[bar][0])


def warmup_size(strategy, bar=None):
    base = strategy.get("bar")
    bar = bar or base
    periods = []
    for operand in operands(strategy):
        if (operand.get("bar") or base) != bar:
            continue
        if operand["kind"] in MACD_KINDS:
            periods.append(operand.get("slow_period", 26) + operand.get("signal_period", 9))
        elif operand["kind"] in (*BOLL_KINDS, "ATR", "VOLUME_SMA"):
            periods.append(operand.get("period", 14 if operand["kind"] == "ATR" else 20))
        else:
            periods.append(operand.get("period", 0))
    return 5 * max(periods, default=0) + 2


def check_continuity(candles, step):
    if any(current.ts - previous.ts != step for previous, current in zip(candles, candles[1:])):
        raise UserError("K 线有缺口，无法可靠判断交叉和下一根开盘。请稍后刷新行情或缩短日期范围。")


def indicator(kind, period, closes):
    if kind == "close":
        return closes
    values = [None] * len(closes)
    if kind == "RSI":
        if len(closes) <= period:
            return values
        changes = [right - left for left, right in zip(closes, closes[1:])]
        gains = sum(max(change, 0) for change in changes[:period]) / period
        losses = sum(max(-change, 0) for change in changes[:period]) / period
        for index in range(period, len(closes)):
            if index > period:
                change = changes[index - 1]
                gains = (gains * (period - 1) + max(change, 0)) / period
                losses = (losses * (period - 1) + max(-change, 0)) / period
            values[index] = (100 - 100 / (1 + gains / losses)) if losses else (100 if gains else 50)
    elif len(closes) >= period:
        total = sum(closes[:period])
        values[period - 1] = total / period
        alpha = 2 / (period + 1)
        for index in range(period, len(closes)):
            if kind == "EMA":
                previous = values[index - 1]
                values[index] = previous + alpha * (closes[index] - previous)
            else:
                total += closes[index] - closes[index - period]
                values[index] = total / period
    return values


def strategy_indicator(kind, period, closes):
    if kind == "close":
        return closes
    # A fixed number of preceding bars gives the same value in a long replay
    # and a live check. Both calculations use the same seed and arithmetic.
    window = 5 * period + 2
    if kind == "SMA":
        return [None] * min(len(closes), period - 1) + [
            sum(closes[end - period:end]) / period for end in range(period, len(closes) + 1)
        ]
    values = indicator(kind, period, closes[:window - 1])
    if len(closes) < window:
        return values
    alpha = 2 / (period + 1) if kind == "EMA" else 1 / period
    tail = window - period - (kind == "RSI")
    decay = 1 - alpha
    weights = [decay ** tail / period] * period
    weights.extend(alpha * decay ** age for age in reversed(range(tail)))
    if kind == "EMA":
        return values + [
            sum(map(mul, weights, closes[end - window:end])) for end in range(window, len(closes) + 1)
        ]
    changes = [right - left for left, right in zip(closes, closes[1:])]
    gains = [max(0, change) for change in changes]
    losses = [max(0, -change) for change in changes]
    result = values
    for end in range(window - 1, len(changes) + 1):
        start = end - (window - 1)
        gain = sum(map(mul, weights, gains[start:end]))
        loss = sum(map(mul, weights, losses[start:end]))
        result.append(100 - 100 / (1 + gain / loss) if loss else (100 if gain else 50))
    return result


def atr_series(candles, period):
    values = [None] * len(candles)
    if len(candles) < period:
        return values
    first = candles[0]
    true_ranges = [first.high - first.low]
    true_ranges.extend(max(current.high - current.low, abs(current.high - previous.close),
                           abs(current.low - previous.close))
                       for previous, current in zip(candles, candles[1:]))
    average = sum(true_ranges[:period]) / period
    values[period - 1] = average
    for index in range(period, len(candles)):
        average = (average * (period - 1) + true_ranges[index]) / period
        values[index] = average
    return values


def macd_lines(closes, fast, slow, signal):
    fast_line = indicator("EMA", fast, closes)
    slow_line = indicator("EMA", slow, closes)
    main = [None if slow_value is None else fast_value - slow_value
            for fast_value, slow_value in zip(fast_line, slow_line)]
    seed = min(slow - 1, len(main))
    signal_line = [None] * seed + indicator("EMA", signal, main[seed:])
    histogram = [None if avg is None else line - avg for line, avg in zip(main, signal_line)]
    return main, signal_line, histogram


def bollinger_series(kind, closes, period, deviations):
    center = strategy_indicator("SMA", period, closes)
    if kind == "BOLL_MIDDLE":
        return center
    direction = 1 if kind == "BOLL_UPPER" else -1
    values = [None] * len(closes)
    for index, mean in enumerate(center):
        if mean is not None:
            window = closes[index - period + 1:index + 1]
            sigma = sqrt(sum((close - mean) ** 2 for close in window) / period)
            values[index] = mean + direction * deviations * sigma
    return values


def calculate_operand(operand, candles, closes, bar, macd_cache):
    kind = operand["kind"]
    if kind == "constant":
        return [operand["value"]] * len(candles)
    if kind in (*LEGACY_INDICATORS, "close"):
        return strategy_indicator(kind, operand.get("period"), closes)
    if kind in MACD_KINDS:
        periods = (operand.get("fast_period", 12), operand.get("slow_period", 26),
                   operand.get("signal_period", 9))
        group = (bar, *periods)
        if group not in macd_cache:
            macd_cache[group] = macd_lines(closes, *periods)
        return macd_cache[group][MACD_KINDS.index(kind)]
    if kind in BOLL_KINDS:
        return bollinger_series(kind, closes, operand.get("period", 20), operand.get("stddev", 2))
    if kind == "ATR":
        return atr_series(candles, operand.get("period", 14))
    if kind in ("VOLUME", "VOLUME_SMA"):
        volumes = [candle.volume for candle in candles]
        if any(volume is None or not isfinite(volume) or volume < 0 for volume in volumes):
            label = BARS[bar][1] if bar in BARS else "该周期"
            raise UserError(f"{label} K 线缺少有效成交量，请使用含成交量的历史行情。")
        if kind == "VOLUME":
            return volumes
        return strategy_indicator("SMA", operand.get("period", 20), volumes)
    raise UserError("策略含有暂不支持的指标。")


class Signals:
    def __init__(self, strategy, candles, higher=None):
        self.strategy = strategy
        self.closes = [candle.close for candle in candles]
        self.series = {}
        base = strategy.get("bar")
        observations = {base: (candles, self.closes)}
        aligned = {}
        for bar in confirmation_bars(strategy):
            rows = (higher or {}).get(bar)
            if not rows:
                raise UserError(f"尚未取得{BARS[bar][1]}确认周期的历史 K 线。")
            step = BARS[bar][0]
            base_step = BARS[base][0]
            close_times = [candle.ts + step for candle in rows]
            aligned[bar] = [bisect_right(close_times, candle.ts + base_step) - 1 for candle in candles]
            observations[bar] = rows, [candle.close for candle in rows]
        macd_cache = {}
        for operand in operands(strategy):
            key = self.key(operand)
            if key in self.series:
                continue
            bar = operand.get("bar") or base
            rows, closes = observations[bar]
            values = calculate_operand(operand, rows, closes, bar, macd_cache)
            if bar in aligned:
                values = [values[index] if index >= 0 else None for index in aligned[bar]]
            scale = operand.get("multiplier", 1)
            if scale != 1:
                values = [None if value is None else value * scale for value in values]
            self.series[key] = values

    @staticmethod
    def key(operand):
        basic = operand["kind"], operand.get("period", operand.get("value"))
        if operand["kind"] not in ADVANCED_INDICATORS and not operand.get("bar") and operand.get("multiplier", 1) == 1:
            return basic
        return (*basic, operand.get("bar"), operand.get("multiplier", 1),
                operand.get("fast_period"), operand.get("slow_period"),
                operand.get("signal_period"), operand.get("stddev"))

    def matches(self, rule, index):
        left, right = (self.series[self.key(rule[key])] for key in ("left", "right"))
        a, b = left[index], right[index]
        if a is None or b is None:
            return False
        op = rule["op"]
        if op == "gt":
            return a > b
        if op == "lt":
            return a < b
        if index == 0 or left[index - 1] is None or right[index - 1] is None:
            return False
        if op == "cross_up":
            return left[index - 1] <= right[index - 1] and a > b
        return left[index - 1] >= right[index - 1] and a < b

    def at(self, index, entry=None, direction=1, allow_short=False):
        price = self.closes[index]
        if entry is not None:
            move = (price / entry - 1) * 100 * direction
            gain, loss = self.strategy["stop_gain"], self.strategy["stop_loss"]
            exit_side = "sell" if direction == 1 else "buy"
            if loss and move <= -loss + 1e-10:
                return Signal(exit_side, [f"止损 {loss:g}%（收盘浮动 {move:+.2f}%）"])
            if gain and move >= gain - 1e-10:
                return Signal(exit_side, [f"止盈 {gain:g}%（收盘浮动 {move:+.2f}%）"])
        side = "sell" if (entry is not None) == (direction == 1) else "buy"
        key = ("short_close" if entry is not None else "short_open") if direction == -1 else side
        signal = self.for_side(index, side, key)
        if signal is None and allow_short and entry is None:
            signal = self.for_side(index, "sell", "short_open")
        return signal

    def for_side(self, index, side, key=None):
        group = self.strategy.get(key or side, self.strategy[side])
        matched = [rule_label(rule) for rule in group["rules"] if self.matches(rule, index)]
        if matched and (group["match"] == "any" or len(matched) == len(group["rules"])):
            return Signal(side, matched)
        return None
