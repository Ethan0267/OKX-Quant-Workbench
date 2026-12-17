"""Single-instrument historical replay for OKX margin and derivatives."""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .backtest import MAX_BARS, confirmation_history, day_start, opening_liquidity, validate_history
from .execution import quantum
from .okx import ApiError, OPTION_FAMILIES, ZERO, decimal, positive, timestamp
from .strategy import (ADVANCED_SIGNAL_MODEL, BARS, DAY, HOUR, SIGNAL_MODEL, Signals, UserError, boundary,
                       check_continuity, confirmation_bars, requires_research, warmup_size)


ONE = Decimal(1)
UNIT = Decimal(100)
TRADFI = frozenset(("3", "4", "5", "6"))
MARKETS = {
    "margin": ("MARGIN",),
    "futures": ("SWAP", "FUTURES", "XPERP"),
    "tradfi": ("SWAP", "FUTURES", "XPERP"),
    "options": tuple(f"OPTION/{family}" for family in OPTION_FAMILIES),
}


def dec(value):
    return Decimal(str(value))


def is_xperp(row):
    return row.get("ruleType") == "xperp" or (
        row.get("ruleType") == "pre_market" and (row.get("instFamily") or "").endswith("_XPERP")
    )


@dataclass(frozen=True)
class Tier:
    ceiling: Decimal
    floor: Decimal
    leverage: Decimal
    initial: Decimal
    maintenance: Decimal
    factor: Decimal
    base_loan: Decimal
    quote_loan: Decimal

    @classmethod
    def load(cls, row):
        return cls(*(decimal(row.get(key), "仓位档位", ZERO) for key in (
            "maxSz", "minSz", "maxLever", "imr", "mmr", "optMgnFactor", "baseMaxLoan", "quoteMaxLoan",
        )))


@dataclass(frozen=True)
class Position:
    quantity: Decimal
    direction: int
    entry: Decimal
    deposit: Decimal
    tier: Tier | None
    carry: Decimal = ZERO
    signal_entry: Decimal = ZERO


class Product:
    def __init__(self, spec, kind, market, settings, tiers, tick_bands=()):
        self.kind = kind
        self.spec = spec
        self.market = market
        self.option = kind == "OPTION"
        self.margin = kind == "MARGIN"
        self.inverse = kind in ("SWAP", "FUTURES") and spec.get("ctType") == "inverse"
        self.mode = settings["margin_mode"]
        self.direction = settings["direction"]
        self.leverage = dec(settings["leverage"])
        self.tiers = sorted((Tier.load(row) for row in tiers), key=lambda tier: tier.ceiling)
        self.tick = positive(spec.get("tickSz"), "价格步长")
        self.tick_bands = sorted(tick_bands, reverse=True)
        self.lot = positive(spec.get("lotSz"), "数量步长")
        self.minimum = positive(spec.get("minSz"), "最小下单量")
        self.limit = decimal(spec.get("maxMktSz"), "最大市价数量", ZERO)
        self.currency = spec.get("quoteCcy" if self.margin else "settleCcy")
        self.underlying = (spec.get("uly") or "").split("-")[0]
        self.option_linear = self.option and spec.get("ctType") == "linear"
        self.option_mmr = {"BTC": dec("0.03"), "ETH": dec("0.05")}.get(self.underlying, dec("0.075"))
        self.unit = "张" if not self.margin else spec.get("baseCcy")
        self.multiplier = ONE if self.margin else (
            positive(spec.get("ctVal"), "合约面值") *
            positive(spec.get("ctMult") or "1", "合约乘数")
        )
        self.strike = positive(spec.get("stk"), "行权价") if self.option else ZERO
        self.call = spec.get("optType") == "C"
        self.fee_rate = dec(settings["fee_pct"]) / UNIT
        self.exercise_rate = dec(settings.get("exercise_fee_pct", 0.02)) / UNIT
        self.slip = dec(settings["slip_pct"]) / UNIT
        self.borrow_rate = dec(settings.get("borrow_pct", 0)) / (UNIT * 365 * 24)
        self.funded = kind == "SWAP" or is_xperp(spec)
        if not self.currency or not self.unit:
            raise UserError("OKX 缺少结算币种或下单单位。")
        if not (self.margin or self.option or spec.get("ctType") in ("linear", "inverse")):
            raise UserError("OKX 缺少合约保证金计价规则。")
        if self.option and not (self.option_linear or self.currency == self.underlying):
            raise UserError("OKX 未返回可识别的期权结算方式。")
        if not self.option:
            cap = min(positive(spec.get("lever"), "最高杠杆"), max(t.leverage for t in self.tiers))
            if self.leverage > cap:
                raise UserError(f"所选模式下品种最高杠杆为 {cap:g} 倍。请降低杠杆。")

    def notional(self, price):
        return self.multiplier / price if self.inverse else self.multiplier * price

    def pnl(self, position, price):
        opened, current = self.notional(position.entry), self.notional(price)
        move = opened - current if self.inverse else current - opened
        return move * position.quantity * position.direction

    def fee(self, price, ts, index_price=None):
        if self.option:
            cap = dec("0.125") if ts < 1_747_292_400_000 else dec("0.07")
            conversion = index_price if self.option_linear else ONE
            return self.multiplier * min(self.fee_rate * conversion, price * cap)
        return self.notional(price) * self.fee_rate

    def execution_price(self, price, side):
        model = price * (ONE + self.slip if side == "buy" else ONE - self.slip)
        direction = ROUND_CEILING if side == "buy" else ROUND_FLOOR
        tick = next((tick for floor, tick in self.tick_bands if model >= floor), self.tick)
        rounded = quantum(model, tick, direction)
        tick = next((tick for floor, tick in self.tick_bands if rounded >= floor), self.tick)
        return quantum(rounded, tick, direction)

    def open_position(self, direction, price, mark, index_price, budget, volume, ts):
        fee = self.fee(price, ts, index_price)
        if self.option and direction == 1:
            deposit = price * self.multiplier
            upper = min(volume, self.limit) if self.limit else volume
            qty = quantum(min(budget / (deposit + fee), upper), self.lot)
            return Position(qty, direction, price, qty * deposit, None) if qty >= self.minimum else None

        best = None
        for tier in self.tiers:
            upper = min(tier.ceiling, volume)
            if self.option:
                otm = max(ZERO, (self.strike - index_price) if self.call else (index_price - self.strike))
                addon = max(dec("0.1"), dec("0.15") - otm / index_price) * tier.factor
                conversion = index_price if self.option_linear else ONE
                deposit = max(dec("0.1") * conversion, addon * conversion + mark - price) * self.multiplier
            else:
                if self.leverage > tier.leverage:
                    continue
                deposit = self.notional(price) * max(ONE / self.leverage, tier.initial)
                if self.margin and direction == -1 and tier.base_loan:
                    upper = min(upper, tier.base_loan)
                if self.margin and direction == 1 and tier.quote_loan and price > deposit:
                    upper = min(upper, tier.quote_loan / (price - deposit))
            if self.limit > ZERO and not self.margin:
                upper = min(upper, self.limit)
            qty = quantum(min(budget / (deposit + fee), upper), self.lot)
            if qty >= self.minimum and (not tier.floor or qty > tier.floor) and (best is None or qty > best.quantity):
                best = Position(qty, direction, price, deposit * qty, tier)
        return best

    def maintenance(self, position, mark, ts, index_price=None):
        if position.tier is None:
            return ZERO
        if self.option:
            # Premium P&L is already included in account equity.
            reference = index_price if self.option_linear else ONE
            if not self.call:
                reference = max(reference, mark)
            maintenance = reference * self.option_mmr * position.tier.factor * self.multiplier
        else:
            maintenance = self.notional(mark) * position.tier.maintenance
        return position.quantity * (maintenance + self.fee(mark, ts, index_price))

    def borrow(self, position, mark):
        if position.direction < 0:
            return position.quantity * mark * self.borrow_rate
        principal = max(ZERO, position.quantity * position.entry - position.deposit)
        return principal * self.borrow_rate

    def delivery(self, price):
        if self.option:
            intrinsic = max(ZERO, price - self.strike if self.call else self.strike - price)
            conversion = price if self.option_linear else ONE
            if not self.option_linear:
                intrinsic /= price
            fee = min(self.exercise_rate * conversion, self.fee_rate * conversion, intrinsic * dec("0.07"))
            return intrinsic, fee * self.multiplier
        return price, self.notional(price) * dec("0.0001")


def run_market_backtest(strategy, settings, market, now, snapshot=None, *, legacy=False):
    category = settings["market"]
    catalog = settings["catalog"]
    kind, _, family = catalog.partition("/")
    kind = "FUTURES" if kind == "XPERP" else kind
    pair, bar = strategy["pair"], strategy["bar"]
    confirmation_bars(strategy)
    step = BARS[bar][0]
    first = day_start(settings["start"], "开始日期")
    end = day_start(settings["end"], "结束日期") + DAY
    last = min(end, boundary(now, step))
    if not 2 <= (last - first) // step <= MAX_BARS:
        raise UserError(f"请选择包含 2 至 {MAX_BARS:,} 根已收盘 K 线的日期范围。")
    try:
        spec = market.historical_instrument(kind, pair, family)
    except ApiError as error:
        cached = snapshot(kind, family, pair) if snapshot and error.code == "51001" else None
        if not cached or not cached.get("expTime") or int(cached["expTime"]) > now:
            raise
        spec = cached
    tradfi = spec.get("instCategory") in TRADFI
    if category in ("futures", "tradfi") and (tradfi != (category == "tradfi") or
            (kind == "FUTURES" and is_xperp(spec) != (catalog == "XPERP"))):
        raise UserError("所选合约与市场或合约类型不一致，请重新选择品种。")
    if kind == "OPTION" and spec.get("instFamily") != family:
        raise UserError("所选期权与标的不一致，请重新选择品种。")
    if spec.get("instCategory") == "3" and market.stock_actions(pair, first, last):
        raise UserError("该区间有 OKX 标记的公司行动（例如分红或拆股）。请选不跨该事件的日期。")
    expires = timestamp(spec["expTime"], "到期时间") if spec.get("expTime") else None
    delivery = None
    if expires and expires <= min(end, now):
        if kind not in ("OPTION", "FUTURES") or expires <= first:
            raise UserError("这个品种在所选区间内没有可回测的在市时间，请修改日期。")
        if end > boundary(expires, DAY) + DAY:
            raise UserError("结束日期最晚可填到期当天。")
        if not legacy and expires != boundary(expires, step):
            raise UserError("所选周期的最后一根 K 线跨越到期时间，无法核对交割前的风险路径。请改用与到期时间对齐的短周期。")
        last = min(last, boundary(expires, step))
        delivery = (expires, market.delivery_price(spec, expires))

    tiers = [] if kind == "OPTION" and settings["direction"] == "long" else market.position_tiers(
        kind, settings["margin_mode"], spec)
    tick_bands = market.option_tick_bands(family) if kind == "OPTION" else ()
    product = Product(spec, kind, category, settings, tiers, tick_bands)
    warmup = warmup_size(strategy)
    history_start = first - warmup * step
    if spec.get("listTime"):
        listed = timestamp(spec["listTime"], "上市时间")
        earliest = boundary(listed + step - 1, step)  # first full bar after listing
        if first < earliest:
            raise UserError("开始日期早于品种上线后的首根完整 K 线，请推迟开始日期。")
        history_start = max(history_start, earliest)
    # TradFi exchange calendars can leave matching gaps in both trade and mark candles.
    candles = market.history(pair, bar, history_start, last)
    count = sum(candle.ts < first for candle in candles)
    if (kind == "OPTION" or tradfi) and not requires_research(strategy):
        # Refuse to start until indicators have their minimum observation count.
        min_warmup = max((operand.get("period", 0) for group in ("buy", "sell", "short_open", "short_close") if group in strategy
                          for rule in strategy[group]["rules"]
                          for operand in (rule["left"], rule["right"])), default=0) + 1
    else:
        min_warmup = warmup
    if count < min_warmup or len(candles) - count < 2:
        raise UserError("成交 K 线或指标预热数据不足，请推迟开始日、选择更短指标周期或换用已上市更久的合约。")
    if tradfi and not legacy:
        validate_history(candles, history_start, last, step, "TradFi 历史行情（缺失时段无法确认是否休市）")
    elif not tradfi:
        if kind == "SWAP":
            validate_history(candles, history_start, last, step, "永续成交和预热 K 线", require_volume=True)
        else:
            check_continuity(candles, step)
            if candles[-1].ts != last - step:
                raise UserError("结束日期之前的收盘行情不完整，请缩短日期范围或稍后重试。")
    if product.margin:
        marks = {row.ts: row for row in candles[count:]}
    else:
        marks = {row.ts: row for row in market.history(pair, bar, first, last, price="mark")}
    if any(candle.ts not in marks for candle in candles[count:]):
        raise UserError("交易 K 线缺少对应的历史标记价格，请缩短日期范围或稍后重试。")
    trade_times = {candle.ts for candle in candles[count:]}
    if tradfi and set(marks) != trade_times:
        raise UserError("TradFi 的成交和标记价格区间不匹配，请缩短日期范围。")
    indexes = {}
    if product.option and (product.option_linear or settings["direction"] != "long"):
        indexes = {row.ts: dec(row.open) for row in market.history(spec["uly"], bar, first, last, price="index")}
        if any(candle.ts not in indexes for candle in candles[count:]):
            raise UserError("期权费用或保证金需要同时具备标的指数和期权标记价格。请选择其他日期。")
    funding = []
    risk_marks = None
    risk_step = min(step, HOUR)
    if product.funded:
        funding, covered = market.funding_history(pair, first, last)
        if not covered:
            raise UserError("无法确认历史资金费率完整。请选择更近的日期或避开结算间隔变动。")
        if kind == "SWAP" and not tradfi:
            risk_rows = (list(marks.values()) if step == risk_step
                         else market.history(pair, "1H", first, last, price="mark"))
            validate_history(risk_rows, first, last, risk_step, "永续标记价格 K 线")
            risk_marks = {row.ts: row for row in risk_rows}
            if any(ts not in risk_marks for ts, _ in funding):
                raise UserError("资金费结算时点缺少标记价，无法核算费用。")
    higher = confirmation_history(strategy, first, last, market)
    daily = []
    if kind == "FUTURES" and spec.get("futureSettlement") is True and settings["margin_mode"] == "cross":
        daily = market.daily_settlements(spec, first, last)
        if not legacy:
            offset = 8 * HOUR
            first_settlement = ((first - offset + DAY - 1) // DAY) * DAY + offset
            if [ts for ts, _ in daily] != list(range(first_settlement, last, DAY)):
                raise UserError("无法确认每日结算完整。请缩短区间，选择结算记录完整的日期。")
    result = replay(strategy, candles, count, last, product, settings, marks, indexes, funding, daily, delivery,
                    risk_marks=risk_marks, higher=higher, limit_option_volume=not legacy)
    assumptions = [
        "逐仓使用分配给当前仓位的资金，全仓使用这次回测的单品种账户资金。",
        "成交使用下一根有行情的 K 线开盘价和滑点，强平按 K 线标记价区间估算为全量平仓。",
        "仓位档位和合约规格取回测当时的 OKX 公开规则。",
    ]
    if risk_marks is not None:
        assumptions.extend([
            "开盘成交使用前一根已收盘 K 线成交量的 10% 作上限，零成交 K 线不撮合。仓位分档和最小委托数量仍适用。",
            "资金费使用结算时点的标记价开盘值与历史实付费率。先检查标记价跳空强平，再对剩余旧仓结算资金费，最后处理同一时点策略委托。",
            "标记价按不超过 1 小时的 K 线回放。跳空按开盘标记价、盘中触线按阈值估算全量强平，实际成交和部分减仓取决于交易所。",
            "资金费覆盖按可见记录的结算间隔核查，间隔变化或数据有疑点会拒绝回测。",
        ])
    elif product.funded:
        assumptions.append("按 OKX 历史实付资金费率计入收支，周期内以该 K 线开盘标记价近似结算价。")
    if product.margin:
        assumptions.append("使用手填年化借贷利率按整点计息，做多借计价币，做空借标的币并以当时价格折算。")
    if product.option:
        assumptions.append("期权买方支付权利金，卖方使用单腿保证金，卖方公式用标的指数近似同到期远期。")
        assumptions.append("期权仅在有成交量的 K 线估算成交，以该 K 线总量作为成交上限。" if legacy else
                           "期权成交量上限取前一根已收盘 K 线成交量的 10%。若本根无成交或成交数据缺失，不估算开盘成交。")
        if product.underlying not in ("BTC", "ETH") and settings["direction"] != "long":
            assumptions.append("该标的的卖方维持保证金基础系数以 7.5% 作估算假设。")
    if spec.get("futureSettlement") is True and settings["margin_mode"] == "cross":
        assumptions.append("全仓合约使用 OKX 公布的每日结算记录调整现金与持仓成本。")
    if delivery:
        assumptions.append("到期时使用 OKX 结算指数关闭剩余仓位并计算交割或行权费用。")
    if tradfi:
        assumptions.append("仅在 OKX 有对应成交和标记价的时段计算信号和成交，休市缺口保留。" if legacy else
                           "当前按连续历史行情验收。无法核实是休市还是缺数据的时段拒绝生成报告。")
    result["settings"] = {
        **settings, "source": "okx", "model": "market", "first": candles[count].ts,
        "through": delivery[0] if delivery else candles[-1].ts, "warmup": count,
        "partial_end": not delivery and last != end, "execution": None, "signal_model": SIGNAL_MODEL,
        "currency": product.currency, "quantity_unit": product.unit, "assumptions": assumptions,
        "funding_source": "OKX 历史实付费率" if product.funded else "",
        "execution_model": "swap-mark-volume-v2" if risk_marks is not None else "market-v1",
        "risk_resolution_minutes": risk_step // 60_000 if risk_marks is not None else None,
        "borrow_currency": (spec.get("baseCcy") if product.direction == "short" else product.currency)
        if product.margin else "",
    }
    if requires_research(strategy):
        result["settings"]["signal_model"] = ADVANCED_SIGNAL_MODEL
        result["settings"]["confirmation_bars"] = list(higher)
    if higher:
        assumptions.append("交易周期收盘时，只使用已经收盘的确认周期 K 线。")
    return result


def replay(strategy, candles, start, end, product, settings, marks, indexes, funding, daily=(), delivery=None,
           risk_marks=None, higher=None, limit_option_volume=True):
    signals = Signals(strategy, candles, higher=higher)
    initial = cash = peak = dec(settings["initial"])
    worst = fees = funding_total = borrow_total = ZERO
    positions, pending = {}, {}
    fills, curve, exceptions = [], [], []
    ledger = []
    funding_events = iter(funding)
    event = next(funding_events, None)
    settlement_events = iter(daily)
    settlement = next(settlement_events, None)
    liquidations = orders = partial = unfilled = 0
    risk_peak, intrabar = initial, ZERO
    size = dec(strategy["size_pct"]) / UNIT
    step = BARS[strategy["bar"]][0]
    direction_mode = settings["direction"]
    hedge = settings.get("position_mode") == "hedge" and direction_mode == "both"

    def record(side, price, qty, fee, candle, reason, signal_ts, action, event_ts=None):
        fills.append({"ts": candle.ts, "signal_ts": signal_ts, "side": side, "price": float(price),
                      "open": candle.open, "quantity": float(qty), "fee": float(fee), "rules": reason,
                      "action": action, "event_ts": candle.ts if event_ts is None else event_ts})

    def post(ts, kind, amount, **detail):
        nonlocal cash
        cash += amount
        ledger.append({"ts": ts, "type": kind, "amount": str(amount), "cash_after": str(cash), **detail})

    def floor_cash(ts):
        if cash < ZERO:
            post(ts, "全仓余额封底调整", -cash)

    def close(direction, price, candle, reason, signal_ts, action="平仓", unit_fee=None, quantity=None, event_ts=None):
        nonlocal fees, liquidations
        position = positions.pop(direction)
        if quantity is not None and quantity < position.quantity:
            share = quantity / position.quantity
            retained = replace(position, quantity=position.quantity - quantity,
                               deposit=position.deposit * (1 - share), carry=position.carry * (1 - share))
            positions[direction] = retained
            position = replace(position, quantity=quantity, deposit=position.deposit - retained.deposit,
                               carry=position.carry - retained.carry)
        side = "sell" if direction > 0 else "buy"
        fee = (product.fee(price, candle.ts, indexes.get(candle.ts)) if unit_fee is None else unit_fee) * position.quantity
        pnl = product.pnl(position, price)
        ts = candle.ts if event_ts is None else event_ts
        post(ts, action, pnl - fee, pnl=str(pnl), fee=str(fee), price=str(price), quantity=str(position.quantity),
             direction=direction, entry=str(position.entry))
        if action == "强平" and product.mode == "isolated":
            adjustment = max(ZERO, -position.deposit - position.carry - (pnl - fee))
            if adjustment:
                post(ts, "逐仓损失封顶调整", adjustment, direction=direction)
        fees += fee
        liquidations += int(action == "强平")
        record(side, price, position.quantity, fee, candle, reason, signal_ts, action, ts)

    def close_for_risk(candle, mark, direction, ts):
        side = "sell" if direction > 0 else "buy"
        price = max(product.tick, product.execution_price(mark, side))
        close(direction, price, candle, ["标记价格触发维持保证金阈值"], ts, "强平", event_ts=ts)

    def equity_at(mark):
        return cash + sum((product.pnl(position, mark) for position in positions.values()), ZERO)

    def first_breach(safe, failed, unsafe):
        if risk_marks is None or safe is None or unsafe(safe):
            return failed
        for _ in range(50):
            mid = (safe + failed) / 2
            if unsafe(mid):
                failed = mid
            else:
                safe = mid
        return failed

    def liquidate(candle, marks_to_check, reference=None, ts=None):
        ts = candle.ts if ts is None else ts
        if product.mode == "cross":
            if not any(position.tier is not None for position in positions.values()):
                return False
            def unsafe(mark):
                maintenance = sum((product.maintenance(pos, mark, candle.ts, indexes.get(candle.ts))
                                   for pos in positions.values()), ZERO)
                return equity_at(mark) <= maintenance
            for mark in marks_to_check:
                if unsafe(mark):
                    trigger = first_breach(reference, mark, unsafe)
                    for direction in list(positions):
                        close_for_risk(candle, trigger, direction, ts)
                    return True
            return False
        forced = False
        for direction, position in list(positions.items()):
            if position.tier is None:
                continue
            mark = min(marks_to_check) if direction > 0 else max(marks_to_check)
            def unsafe(price):
                return position.deposit + position.carry + product.pnl(position, price) <= product.maintenance(
                    position, price, candle.ts, indexes.get(candle.ts))
            if unsafe(mark):
                close_for_risk(candle, first_breach(reference, mark, unsafe), direction, ts)
                forced = True
        return forced

    def carry(position, amount):
        positions[position.direction] = replace(position, carry=position.carry + amount)

    def apply_events(until, mark):
        nonlocal event, funding_total, settlement
        while event is not None and event[0] < until:
            for position in list(positions.values()):
                amount = -position.direction * position.quantity * product.notional(mark) * event[1]
                carry(position, amount)
                post(event[0], "资金费", amount, rate=str(event[1]), mark=str(mark), direction=position.direction,
                     quantity=str(position.quantity), notional=str(position.quantity * product.notional(mark)))
                funding_total += amount
            event = next(funding_events, None)
        while settlement is not None and settlement[0] < until:
            for direction, position in positions.items():
                price = settlement[1]
                post(settlement[0], "每日结算", product.pnl(position, price), direction=direction)
                positions[direction] = replace(position, entry=price)
            settlement = next(settlement_events, None)

    def free_collateral(mark):
        if product.mode == "isolated":
            committed = sum((max(ZERO, pos.deposit + pos.carry) for pos in positions.values()), ZERO)
            return max(ZERO, cash - committed)
        committed = sum((pos.deposit for pos in positions.values()), ZERO)
        return max(ZERO, equity_at(mark) - committed)

    for index in range(start, len(candles)):
        candle = candles[index]
        mark = risk_marks[candle.ts] if risk_marks is not None else marks[candle.ts]
        opening, closing = dec(mark.open), dec(mark.close)
        liquidated = liquidate(candle, [opening]) if risk_marks is not None else False
        apply_events(candle.ts + 1, opening)
        liquidated |= liquidate(candle, [opening])
        if not positions:
            floor_cash(candle.ts)
        constrained = risk_marks is not None or (product.option and limit_option_volume)
        if constrained:
            volume = opening_liquidity(candles[index - 1] if index else None, candle)
            if product.option and candle.volume is None:
                volume = ZERO
        else:
            volume = dec(candle.volume) if product.option and candle.volume is not None else Decimal("Infinity")
        retry = {}
        if not liquidated:
            for direction, (signal_ts, signal, exiting) in sorted(pending.items(), key=lambda item: not item[1][2]):
                price = product.execution_price(dec(candle.open), signal.side)
                orders += 1
                current = positions.get(direction)
                needed = product.minimum
                if exiting:
                    needed = product.minimum if constrained else current.quantity
                if price <= ZERO or volume < needed:
                    exceptions.append({"ts": candle.ts, "side": signal.side, "reason": "可用成交价或成交量不足。"})
                    unfilled += 1
                    if exiting:
                        retry[direction] = (signal_ts, signal, exiting)
                    continue
                if exiting:
                    quantity = current.quantity
                    if constrained:
                        cap = min(volume, product.limit) if product.limit else volume
                        quantity = quantum(min(current.quantity, cap), product.lot)
                        if quantity < product.minimum:
                            exceptions.append({"ts": candle.ts, "side": signal.side, "reason": "低于最小平仓委托量。"})
                            retry[direction] = (signal_ts, signal, exiting)
                            unfilled += 1
                            continue
                        volume -= quantity
                        if quantity < current.quantity:
                            partial += 1
                            retry[direction] = (signal_ts, signal, exiting)
                            exceptions.append({"ts": candle.ts, "side": signal.side, "reason": "部分平仓，余量下次尝试。"})
                    close(direction, price, candle, signal.rules, signal_ts, quantity=quantity)
                    continue
                funds = free_collateral(opening) * size
                index_price = indexes.get(candle.ts)
                position = product.open_position(direction, price, opening, index_price, funds, volume, candle.ts)
                if not position:
                    exceptions.append({"ts": candle.ts, "side": signal.side, "reason": "资金或仓位档位不足以达到最小下单量。"})
                    unfilled += 1
                    continue
                if constrained:
                    requested = product.open_position(direction, price, opening, index_price, funds,
                                                      Decimal("Infinity"), candle.ts)
                    if requested and position.quantity < requested.quantity:
                        partial += 1
                        exceptions.append({"ts": candle.ts, "side": signal.side, "reason": "部分开仓，余量撤销。"})
                    volume -= position.quantity
                fee = product.fee(price, candle.ts, index_price) * position.quantity
                positions[direction] = replace(position, signal_entry=price)
                action = "开多" if direction == 1 else "开空"
                post(candle.ts, action, -fee, fee=str(fee), price=str(price), quantity=str(position.quantity),
                     direction=direction, deposit=str(position.deposit))
                fees += fee
                record(signal.side, price, position.quantity, fee, candle, signal.rules, signal_ts, action)

        after_bar = min(candle.ts + step, end)
        if risk_marks is None:
            liquidated |= liquidate(candle, [dec(mark.low), dec(mark.high)])
            apply_events(after_bar, opening)
        else:
            for ts in range(candle.ts, after_bar, min(step, HOUR)):
                sub = risk_marks[ts]
                sub_open = dec(sub.open)
                if ts != candle.ts:
                    liquidated |= liquidate(candle, [sub_open], ts=ts)
                    apply_events(ts + 1, sub_open)
                liquidated |= liquidate(candle, [sub_open], ts=ts)
                extremes = [dec(sub.low), dec(sub.high)]
                risk_peak = max(risk_peak, equity_at(sub_open))
                low_equity = min(equity_at(price) for price in extremes)
                triggered = liquidate(candle, extremes, reference=sub_open, ts=ts)
                liquidated |= triggered
                if not positions:
                    floor_cash(ts)
                closing = dec(sub.close)
                if triggered:
                    low_equity = min(cash, equity_at(closing))
                intrabar = max(intrabar, (risk_peak - max(ZERO, low_equity)) / risk_peak)
                risk_peak = max(risk_peak, equity_at(closing))
        if product.margin and positions:
            position = next(iter(positions.values()))
            checkpoint = (candle.ts // HOUR + 1) * HOUR
            hours = max(0, (after_bar - checkpoint) // HOUR + 1)
            amount = product.borrow(position, closing) * hours
            carry(position, -amount)
            if amount:
                post(after_bar, "借贷利息", -amount, direction=position.direction)
            borrow_total += amount
        liquidated |= liquidate(candle, [closing])
        if not positions:
            floor_cash(candle.ts)
        equity = max(ZERO, equity_at(closing))
        peak = max(peak, equity)
        worst = max(worst, (peak - equity) / peak)
        curve.append([candle.ts, float(equity)])
        pending = {direction: order for direction, order in retry.items() if direction in positions}
        if liquidated or equity <= ZERO:
            continue

        if hedge:
            directions = (1, -1)
        elif positions:
            directions = tuple(positions)
        else:
            directions = (-1,) if direction_mode == "short" else (1,)
        for direction in directions:
            if direction in pending:
                continue
            position = positions.get(direction)
            signal = signals.at(index, float(position.signal_entry) if position else None, direction,
                                allow_short=not (positions or hedge) and direction_mode == "both")
            if signal:
                target = direction if position else (1 if signal.side == "buy" else -1)
                pending[target] = (candle.ts + step, signal, bool(position))

    if delivery:
        ts, settlement_price = delivery
        price, fee = product.delivery(settlement_price)
        settled = replace(candles[-1], ts=ts)
        for direction in list(positions):
            close(direction, price, settled, ["使用 OKX 到期结算指数"], ts,
                  "行权结算" if product.option else "到期交割", unit_fee=fee)
        floor_cash(ts)
        worst = max(worst, (peak - cash) / peak)
        curve.append([ts, float(cash)])
    unrealized = sum((product.pnl(pos, closing) for pos in positions.values()), ZERO)
    final = curve[-1][1]
    long_qty = positions[1].quantity if 1 in positions else ZERO
    short_qty = positions[-1].quantity if -1 in positions else ZERO
    return {
        "candles": [candle.row() for candle in candles[start:]], "curve": curve, "fills": fills,
        "exceptions": exceptions, "ledger": ledger, "metrics": {
            "return_pct": (final / float(initial) - 1) * 100, "drawdown_pct": float(worst * UNIT),
            "orders": orders, "partial": partial, "unfilled": unfilled, "trades": len(fills), "final": final,
            "fees": float(fees), "position": float(long_qty - short_qty),
            "position_long": float(long_qty), "position_short": float(short_qty),
            "funding": float(funding_total), "borrow_interest": float(borrow_total), "liquidations": liquidations,
            "cash_final": str(cash), "unrealized_final": str(unrealized),
            "equity_floor_adjustment": str(max(ZERO, -cash - unrealized)),
            "intrabar_drawdown_pct": float(max(intrabar, worst) * UNIT) if risk_marks is not None else None,
        },
    }
