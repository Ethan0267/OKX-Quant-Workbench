"""Historical signals and next-open execution models."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import cos, sin

from .execution import FEE_RESERVE, PRICE_BUFFER, buy_budget, quantum, read_limits
from .okx import Instrument, ZERO, wire
from .strategy import (
    ADVANCED_SIGNAL_MODEL, BARS, DAY, HOUR, SIGNAL_MODEL, Candle, Signal, Signals, UserError, boundary,
    confirmation_bars, number, requires_research, warmup_size,
)

SHANGHAI = timezone(timedelta(hours=8))
SAMPLE_START = "2025-04-01"
SAMPLE_END = "2025-04-30"
MAX_BARS = 8_000
UNLIMITED = Decimal("Infinity")
VOLUME_SHARE = Decimal("0.10")
SAMPLE_INSTRUMENT = Instrument("BTC", "USDT", Decimal("0.01"), Decimal("0.000001"),
                               Decimal("0.00001"), ZERO, ZERO, "")


def day_start(value, label):
    try:
        day = date.fromisoformat(value)
        return int(datetime.combine(day, time(), SHANGHAI).timestamp() * 1000)
    except (TypeError, ValueError, OverflowError) as exc:
        raise UserError(f"请选择有效的{label}，格式为 年-月-日。") from exc


def sample_candles(start, end):
    epoch = day_start(SAMPLE_START, "样例日期")

    def close(index):
        return 74_600 + 10.2 * index + 3600 * sin(index / 39) + 1600 * sin(index / 14) + 335 * sin(index / 3.4)

    candles = []
    for ts in range(start, end, HOUR):
        index = (ts - epoch) // HOUR
        c = close(index)
        o = close(index - 1) + 108 * sin(index * 0.93)
        high = max(o, c) + 125 + 87 * (1 + cos(index * 0.58))
        low = min(o, c) - 134 - 72 * (1 + sin(index * 0.83))
        candles.append(Candle(ts, round(o, 2), round(high, 2), round(low, 2), round(c, 2)))
    return candles


@dataclass(frozen=True)
class FillAttempt:
    requested: Decimal
    quantity: Decimal
    price: Decimal
    reason: str = ""


@dataclass(frozen=True)
class SimulatedIOC:
    instrument: Instrument
    fill_fraction: Decimal
    max_order: Decimal
    max_position: Decimal
    daily_loss: Decimal

    def submit(self, side, opening, size_pct, fee_rate, slip_rate, position, balance, daily_pnl,
               liquidity=UNLIMITED, quote_usd=None, use_limit=True):
        instrument = self.instrument
        max_order = self.max_order
        if quote_usd is not None and instrument.max_usd > ZERO:
            max_order = min(max_order, instrument.max_usd / quote_usd)
        if side == "buy":
            if daily_pnl <= -self.daily_loss:
                return FillAttempt(ZERO, ZERO, ZERO, "达到日内亏损上限，跳过开仓。")
            limit = quantum(opening * (1 + PRICE_BUFFER), instrument.tick)
            price = quantum(opening * (1 + slip_rate), instrument.tick, ROUND_CEILING)
            if not use_limit:
                limit = price
            budget = buy_budget(balance, size_pct, max_order, self.max_position - position * limit,
                                fee=max(fee_rate, FEE_RESERVE))
            size = budget / limit if limit > ZERO else ZERO
            marketable = price <= limit
        else:
            limit = quantum(opening * (1 - PRICE_BUFFER), instrument.tick, ROUND_CEILING)
            price = quantum(opening * (1 - slip_rate), instrument.tick, ROUND_FLOOR)
            if not use_limit:
                limit = price
            size = min(position, max_order / max(opening, limit))
            marketable = price >= limit
        if instrument.max_size > ZERO:
            size = min(size, instrument.max_size)
        requested = quantum(size, instrument.lot)
        if requested < instrument.minimum:
            return FillAttempt(ZERO, ZERO, ZERO, "资金、仓位或限额对应的数量低于最小下单量。")
        if not marketable or price <= ZERO:
            return FillAttempt(requested, ZERO, ZERO, "估算成交价超出保护限价，委托撤销。")
        quantity = quantum(min(requested * self.fill_fraction, liquidity), instrument.lot)
        reason = ""
        if quantity < requested:
            reason = "受成交量上限或可成交比例约束，剩余撤销。" if quantity else "无可用成交量或不足一个数量步长。"
        return FillAttempt(requested, quantity, price, reason)


def next_open_fill(side, opening, size_pct, fee_rate, slip_rate, position, balance):
    if side == "buy":
        price = opening * (1 + slip_rate)
        quantity = balance * size_pct / (100 * (1 + fee_rate) * price)
    else:
        price = opening * (1 - slip_rate)
        quantity = position
    return FillAttempt(quantity, quantity, price)


def validate_history(candles, start, end, step, label, require_volume=False):
    if len(candles) != (end - start) // step or any(
            candle.ts != start + index * step for index, candle in enumerate(candles)):
        raise UserError(f"{label}有缺口或时间不对齐，请缩短区间或稍后刷新。")
    if require_volume and any(candle.volume is None or not 0 <= candle.volume < float("inf") for candle in candles):
        raise UserError(f"{label}缺少有效成交量，无法估算成交。")


def confirmation_history(strategy, first, end, market, sample_history=None):
    series = {}
    for bar in confirmation_bars(strategy):
        step, label = BARS[bar]
        start = boundary(first, step) - (warmup_size(strategy, bar) + 1) * step
        last = boundary(end, step)
        if sample_history is None:
            candles = market.history(strategy["pair"], bar, start, last)
        else:
            hourly = sample_history(start, last)
            validate_history(hourly, start, last, HOUR, f"{label}样例底层 K 线")
            hours = step // HOUR
            candles = []
            for i in range(0, len(hourly), hours):
                chunk = hourly[i:i + hours]
                candles.append(Candle(chunk[0].ts, chunk[0].open, max(c.high for c in chunk),
                                      min(c.low for c in chunk), chunk[-1].close))
        validate_history(candles, start, last, step, f"{label}确认周期 K 线（含预热）")
        series[bar] = candles
    return series


def opening_liquidity(previous, current):
    # The opening price on a zero-trade bar can be a carried-forward quote.
    if current.volume == 0 or previous is None or previous.volume in (None, 0):
        return ZERO
    return Decimal(str(previous.volume)) * VOLUME_SHARE


def simulate(strategy, candles, start, end, initial, fee_rate, slip_rate, execution=None,
             quote_marks=None, use_limit=True, volume_model=False, higher=None):
    signals = Signals(strategy, candles, higher=higher)
    balance = peak = day_open = Decimal(str(initial))
    position = entry = max_drawdown = fees = ZERO
    fee_rate, slip_rate = Decimal(str(fee_rate)), Decimal(str(slip_rate))
    size_pct = Decimal(str(strategy["size_pct"]))
    fills, exceptions, curve, series = [], [], [], []
    intrabar_drawdown = ZERO
    orders = partial = unfilled = 0
    day = None
    pending = None
    exit_rules = None
    step = BARS[strategy["bar"]][0]

    for index, candle in enumerate(candles):
        if candle.ts < start or candle.ts >= end:
            continue
        opening = Decimal(str(candle.open))
        if execution and day != boundary(candle.ts, DAY):
            day = boundary(candle.ts, DAY)
            day_open = balance + position * opening
        if pending:
            signal_ts, signal = pending
            if execution:
                attempt = execution.submit(signal.side, opening, size_pct, fee_rate, slip_rate, position, balance,
                                           balance + position * opening - day_open,
                                           opening_liquidity(candles[index - 1] if index else None, candle)
                                           if volume_model else UNLIMITED,
                                           quote_marks[candle.ts] if quote_marks else None, use_limit)
            else:
                attempt = next_open_fill(signal.side, opening, size_pct, fee_rate, slip_rate, position, balance)
            orders += 1
            quantity, price = attempt.quantity, attempt.price
            if not quantity:
                unfilled += 1
            elif quantity < attempt.requested:
                partial += 1
            if attempt.reason:
                exceptions.append({
                    "ts": candle.ts, "side": signal.side, "requested": float(attempt.requested),
                    "quantity": float(quantity), "reason": attempt.reason,
                })
            if quantity:
                notional = quantity * price
                fee = notional * fee_rate
                fee_in_base = volume_model and signal.side == "buy"
                cash_delta = -notional - (ZERO if fee_in_base else fee)
                if signal.side == "buy":
                    received = quantity * (1 - fee_rate) if fee_in_base else quantity
                    entry = (entry * position + received * price) / (position + received)
                    position += received
                else:
                    cash_delta = notional - fee
                    position -= quantity
                    if not position:
                        entry = ZERO
                balance += cash_delta
                fees += fee
                fills.append({
                    "ts": candle.ts, "signal_ts": signal_ts, "side": signal.side, "price": float(price),
                    "open": candle.open, "quantity": float(quantity), "fee": float(fee), "rules": signal.rules,
                    "cash_after": str(balance), "quantity_after": str(position),
                    "cash_change": str(cash_delta), "fee_exact": str(quantity * fee_rate if fee_in_base else fee),
                    "fee_currency": strategy["pair"].split("-")[int(not fee_in_base)],
                    "fee_quote": str(fee), "quantity_exact": str(quantity), "price_exact": str(price),
                })
        equity = balance + position * Decimal(str(candle.close))
        low_equity = balance + position * Decimal(str(candle.low))
        opening_peak = max(peak, balance + position * opening)
        intrabar_drawdown = max(intrabar_drawdown, (opening_peak - low_equity) / opening_peak)
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
        curve.append([candle.ts, float(equity)])
        series.append(candle.row())
        holding = position >= execution.instrument.minimum if execution else bool(position)
        signal = Signal("sell", exit_rules) if holding and exit_rules else signals.at(index, float(entry) if holding else None)
        exit_rules = signal.rules if execution and signal and signal.side == "sell" else None
        pending = (candle.ts + step, signal) if signal else None

    if not curve:
        raise UserError("该区间没有可用于回测的已收盘 K 线。")
    final = curve[-1][1]
    return {
        "candles": series, "curve": curve, "fills": fills, "exceptions": exceptions,
        "metrics": {
            "return_pct": (final / initial - 1) * 100,
            "drawdown_pct": float(max_drawdown * 100), "orders": orders, "partial": partial, "unfilled": unfilled,
            "trades": len(fills), "final": final, "fees": float(fees), "position": float(position),
            "cash_final": str(balance), "intrabar_drawdown_pct": float(max(intrabar_drawdown, max_drawdown) * 100),
        },
    }


def run_backtest(strategy, raw, market, now, *, sample_history=sample_candles, sample_instrument=None):
    first = day_start(raw.get("start"), "开始日期")
    end = day_start(raw.get("end"), "结束日期") + DAY
    initial = number(raw.get("initial"), "初始资金", 0.01, 1e10)
    fee_pct = number(raw.get("fee_pct"), "手续费（%）", 0, 10)
    slip_pct = number(raw.get("slip_pct"), "滑点（%）", 0, 10)
    step = BARS[strategy["bar"]][0]
    confirmation_bars(strategy)
    if first >= end:
        raise UserError("结束日期应等于或晚于开始日期。")
    source = raw.get("source")
    last = min(end, boundary(now, step)) if source == "okx" else end
    if last <= first:
        raise UserError("开始日期之后还没有已收盘 K 线。")
    if (last - first) // step > MAX_BARS:
        raise UserError(f"单次回测最多 {MAX_BARS:,} 根 K 线。请缩短日期范围或改用更长周期的策略。")
    if (last - first) // step < 2:
        raise UserError("至少需要两根已收盘 K 线才能模拟下一根开盘成交。")
    warmup = warmup_size(strategy)
    history_start = first - warmup * step
    model = raw.get("model", "open")
    if model not in ("open", "ioc"):
        raise UserError("请选择成交模拟方式。")
    if model == "ioc":
        fill_pct = number(raw.get("fill_pct", 100), "可成交比例（%）", 0, 100)
        limits = read_limits(raw, optional=True)

    if source == "sample":
        if strategy["pair"] != "BTC-USDT" or strategy["bar"] != "1H":
            raise UserError("内置样例只覆盖 BTC-USDT 1 小时，请换用该周期的版本或选择 OKX 公开行情。")
        if first < day_start(SAMPLE_START, "样例开始日期") or end > day_start(SAMPLE_END, "样例结束日期") + DAY:
            raise UserError(f"内置样例日期为 {SAMPLE_START} 至 {SAMPLE_END}。")
        candles = sample_history(history_start, last)
    elif source == "okx":
        candles = market.history(strategy["pair"], strategy["bar"], history_start, last)
    else:
        raise UserError("请选择回测行情来源。")
    validate_history(candles, history_start, last, step, "成交和预热 K 线",
                     require_volume=source == "okx")
    higher = confirmation_history(strategy, first, last, market, sample_history if source == "sample" else None)
    execution, execution_settings = None, None
    quote_marks = None
    if model == "ioc" or source == "okx":
        if source == "sample":
            instrument = sample_instrument() if sample_instrument else SAMPLE_INSTRUMENT
        else:
            instrument = market.instrument(strategy["pair"])
        if model == "open":
            fill_pct, limits = 100, {}
        if source == "okx" and instrument.max_usd > ZERO:
            if instrument.quote == "USD":
                quote_marks = {ts: Decimal(1) for ts in range(first, last, step)}
            else:
                reference = market.history(f"{instrument.quote}-USD", strategy["bar"], first, last, price="index")
                validate_history(reference, first, last, step, "计价币美元指数")
                quote_marks = {c.ts: Decimal(str(c.open)) for c in reference}
        execution = SimulatedIOC(
            instrument, Decimal(str(fill_pct)) / 100, Decimal(limits.get("max_order", UNLIMITED)),
            Decimal(limits.get("max_position", UNLIMITED)), Decimal(limits.get("daily_loss", UNLIMITED)),
        )
        execution_settings = {
            "fill_pct": fill_pct, "limits": limits, "buffer_pct": float(PRICE_BUFFER * 100),
            "tick": wire(instrument.tick), "lot": wire(instrument.lot), "minimum": wire(instrument.minimum),
            "max_size": wire(instrument.max_size),
            "max_usd": wire(instrument.max_usd),
        }
    result = simulate(strategy, candles, first, last, initial, fee_pct / 100, slip_pct / 100, execution=execution,
                      quote_marks=quote_marks, use_limit=model == "ioc", volume_model=source == "okx", higher=higher)
    result["settings"] = {
        "initial": initial, "fee_pct": fee_pct, "slip_pct": slip_pct, "source": source,
        "start": raw["start"], "end": raw["end"], "warmup": warmup,
        "first": first, "through": last - step, "partial_end": last != end, "model": model,
        "execution": execution_settings, "signal_model": SIGNAL_MODEL,
        "execution_model": "spot-volume-v2" if source == "okx" else "sample-v1",
        "assumptions": (["开盘成交量以之前已收盘一根 K 线成交量的 10% 为上限。无成交的 K 线没有可用于撮合的开盘价。",
                         "买入手续费从收到的标的币扣除，卖出手续费从计价币收入扣除。累计手续费按成交价折成计价币。",
                         "滑点和手续费按输入计算，K 线成交是估算。委托精度和限额取查询时的公开规格。"]
                        if source == "okx" else []),
    }
    if requires_research(strategy):
        result["settings"]["signal_model"] = ADVANCED_SIGNAL_MODEL
        result["settings"]["confirmation_bars"] = list(higher)
    if higher:
        result["settings"]["assumptions"].append("交易周期收盘时，只使用已经收盘的确认周期 K 线。")
    return result
