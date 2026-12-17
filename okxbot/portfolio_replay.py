"""Closed signals, shared next-open liquidity, fixed weights and frozen data."""

import itertools
from collections import defaultdict
from copy import deepcopy
from dataclasses import asdict
from decimal import ROUND_CEILING
from decimal import Decimal as D

from .backtest import (
    MAX_BARS,
    SAMPLE_INSTRUMENT,
    confirmation_history,
    day_start,
    opening_liquidity,
    next_open_fill,
    sample_candles,
    validate_history,
)
from .execution import FEE_RESERVE, buy_budget
from .portfolio import amount, approve, fill, reconcile_assets, require, risk, terminal
from .portfolio_runner import remainder, schedule
from .strategy import BARS, DAY, Candle, Signal, Signals, UserError, warmup_size


def capture(config, raw, market, now):
    start = day_start(raw.get("start"), "开始日期")
    end = day_start(raw.get("end"), "结束日期") + DAY
    sample = raw.get("source") == "sample"
    require(sample or raw.get("source") == "okx" and end <= now, "请选择已结束的完整日期。")
    data = {}
    specs = {}
    for key, m in config["members"].items():
        s = m["strategy"]
        pair, bar = s["pair"], s["bar"]
        step = BARS[bar][0]
        require(2 <= (end - start) // step <= MAX_BARS, "每个策略需要 2 至 8000 根完整 K 线。")
        first = start - (warmup_size(s) + 1) * step
        if sample:
            require((pair, bar) == ("BTC-USDT", "1H"), "合成样例限 BTC-USDT 1 小时。")
            rows = [Candle(*c.row(), 100) for c in sample_candles(first, end)]
            spec = SAMPLE_INSTRUMENT
        else:
            rows = market.history(pair, bar, first, end)
            spec = market.instrument(pair)
        validate_history(rows, first, end, step, pair, True)
        require(
            all(
                0 < c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high < float("inf")
                for c in rows
            ),
            "行情价格异常。",
        )
        higher = confirmation_history(s, first, end, market, sample_candles if sample else None)
        data[key] = {
            "rows": [c.row() + [c.volume] for c in rows],
            "higher": {b: [c.row() + [c.volume] for c in cs] for b, cs in higher.items()},
        }
        if not sample and spec.max_usd > 0:
            index = market.history(f"{spec.quote}-USD", bar, start, end, price="index")
            validate_history(index, start, end, step, "计价币美元指数")
            data[key]["usd"] = {str(c.ts): str(c.open) for c in index}
        specs[pair] = {f: str(v) for f, v in asdict(spec).items()}
    return {
        "execution_version": 2,
        "config": deepcopy(config),
        "data": data,
        "specs": specs,
        "start": start,
        "end": end,
        "source": raw["source"],
        "fee": str(amount(raw.get("fee", 0), 0, 10) / 100),
        "slip": str(amount(raw.get("slip", 0), 0, 10) / 100),
    }


class Replay:
    def __init__(self, snap, keys=None, book=None):
        self.snap = snap
        require(snap.get("execution_version", 1) in (1, 2), "未知成交版本。")
        self.current = snap.get("execution_version") == 2
        self.book = book or deepcopy(snap["config"])
        members = self.book["members"]
        if keys is not None:
            require(keys and set(keys) <= set(members), "请保留至少一个策略。")
            self.book["reserve"] = str(
                D(self.book["reserve"]) + sum(D(m["budget"]) for k, m in members.items() if k not in keys)
            )
            self.book["members"] = members = {k: members[k] for k in keys}
        self.opens = defaultdict(list)
        self.closes = defaultdict(dict)
        self.signals = {}
        self.rows = {}
        for k, m in members.items():
            if book is None:
                m["status"] = "运行"
            s = m["strategy"]
            step = BARS[s["bar"]][0]
            data = snap["data"][k]
            rows = self.rows[k] = [Candle(*r) for r in data["rows"]]
            higher = {b: [Candle(*r) for r in series] for b, series in data["higher"].items()}
            self.signals[k] = Signals(s, rows, higher)
            for i, c in enumerate(rows):
                if c.ts >= snap["start"]:
                    self.opens[c.ts].append((step, int(k), i))
                    self.closes[c.ts + step][s["pair"]] = str(c.close)
        self.timeline = sorted(set(self.opens) | set(self.closes))
        self.marks = self.book.setdefault("marks", {})
        self.curve = self.book.setdefault("curve", [])

    def close(self, ts):
        if self.curve and self.curve[-1]["ts"] == ts:
            return
        b = self.book
        self.marks.update(self.closes[ts])
        if self.closes[ts] or not self.curve:
            _, equity, values = risk(b, self.marks, ts - 1)
            invested = {k: str(v - D(b["members"][k]["cash"])) for k, v in values.items()}
            self.curve.append(
                {
                    "ts": ts,
                    "equity": str(equity),
                    "values": {k: str(v) for k, v in values.items()},
                    "invested": invested,
                }
            )

    def step(self, ts):
        self.close(ts)
        b = self.book
        liquidity = {}
        pending = []
        for step, n, i in sorted(self.opens[ts]):
            k = str(n)
            m = b["members"][k]
            s = m["strategy"]
            pair = s["pair"]
            rows = self.rows[k]
            if pair in liquidity:
                require(D(self.marks[pair]) == D(str(rows[i].open)), "同品种开盘价冲突，请重新获取数据。")
            if pair not in liquidity:
                self.marks[pair] = str(rows[i].open)
                liquidity[pair] = opening_liquidity(rows[i - 1], rows[i])
            if m["status"] != "运行" or b["emergency"]:
                continue
            if self.current and rows[i - 1].ts < self.snap["start"]:
                continue
            tradable = D(m["qty"]) >= D(self.snap["specs"][pair]["minimum"])
            entry = float(D(m["cost"]) / D(m["qty"])) if tradable else None
            if self.current and tradable:
                entry = float(m["entry_price"])
            if not tradable:
                m.pop("exit", None)
            if m.get("exit") and (ts > m["exit"]["end"] or m["exit"]["attempt"] > 3):
                m["status"] = "暂停"
                b["events"].append({"ts": ts, "key": k, "reason": "补卖到期，暂停并保留余仓。"})
                continue
            signal = (
                Signal("sell", ["补卖已确认余量"]) if m.get("exit") else self.signals[k].at(i - 1, entry)
            )
            if signal:
                pending.append((signal.side == "buy", n, signal))
        if self.opens[ts]:
            risk(b, self.marks, ts)
        for buy, n, signal in sorted(pending):
            k = str(n)
            pair = b["members"][k]["strategy"]["pair"]
            try:
                self.execute(ts, k, signal, liquidity)
            except UserError as err:
                if any(o["state"] == "待核对" for o in b["orders"].values()):
                    raise
                b["events"].append({"ts": ts, "key": k, "reason": str(err)})

    def execute(self, ts, k, signal, liquidity):
        b = self.book
        m = b["members"][k]
        s = m["strategy"]
        pair = s["pair"]
        spec = self.snap["specs"][pair]
        lot, tick = D(spec["lot"]), D(spec["tick"])
        fee, slip = D(self.snap["fee"]), D(self.snap["slip"])
        buy = signal.side == "buy"
        opening = D(self.marks[pair])
        px = opening * (1 + slip if buy else 1 - slip) / tick
        px = (px.to_integral_value(rounding=ROUND_CEILING) if buy else px // 1) * tick
        require(px > 0, "价格低于最小步长。")
        funds = min(D(m["budget"]), D(m["cash"])) * D(str(s["size_pct"])) / 100
        qty = min(funds, D(m["single"])) / px if buy else D(m["qty"])
        quote_fee = self.current and self.snap["source"] == "sample" and buy
        if self.current:
            cash = D(m["cash"])
            pct = D(str(s["size_pct"]))
            cap = min(D(m["single"]), D(m["budget"]))
            if self.snap["source"] == "sample":
                attempt = next_open_fill(signal.side, opening, pct, fee, slip, D(m["qty"]), cash)
                px = attempt.price
                qty = min(attempt.quantity, cap / (1 + fee) / px) if buy else attempt.quantity
            elif buy:
                qty = buy_budget(cash, pct, cap, cap, max(fee, FEE_RESERVE)) / px
        if m.get("exit"):
            qty = remainder(m, ts, lot, D(spec["minimum"]))
        if D(spec["max_size"]):
            qty = min(qty, D(spec["max_size"]))
        if D(spec["max_usd"]):
            usd = D(1)
            if self.current and self.snap["source"] == "okx":
                usd = amount(self.snap["data"][k]["usd"][str(ts)])
                require(usd > 0, "计价币美元指数异常。")
            basis = max(opening, px) if self.current and not buy else px
            qty = min(qty, D(spec["max_usd"]) / usd / basis)
        qty = qty // lot * lot
        require(qty >= D(spec["minimum"]) and qty > 0, "不足最小委托量，保留余量。")
        oid = approve(b, k, ts, signal.side, qty, px, fee if quote_fee else 0, self.marks, ts)
        o = b["orders"][oid]
        o.update(ts=ts, opening=str(opening), rules=signal.rules)
        actual = min(qty, liquidity[pair] // lot * lot)
        if actual:
            base = buy and not quote_fee
            previous = D(m["qty"])
            fill(b, oid, oid, actual, px, actual * fee * (1 if base else px), base)
            if self.current and buy:
                received = D(m["qty"]) - previous
                m["entry_price"] = str((previous * D(m.get("entry_price", 0)) + received * px) / D(m["qty"]))
            liquidity[pair] -= actual
        terminal(b, oid, actual)
        if not buy and 0 < D(m["qty"]) < D(spec["minimum"]):
            m.pop("exit", None)
            b["events"].append(
                {"ts": ts, "key": k, "reason": f"保留零头 {m['qty']} {pair.split('-')[0]}。"}
            )
        elif not buy:
            schedule(b, oid, ts)

    def run(self):
        for ts in self.timeline:
            self.step(ts)
        reconcile_assets(self.book)
        return self.book


def validate_windows(curve):
    # Frozen versions and weights. Walk forward without fitting on future returns.
    length = len(curve) - 1

    def window(a, b):
        base = D(curve[a]["equity"])
        return {
            "start": curve[a]["ts"],
            "end": curve[b]["ts"],
            "pct": float((D(curve[b]["equity"]) / base - 1) * 100) if base else None,
        }

    if length < 6:
        return []
    cuts = [length // 2, 2 * length // 3, 5 * length // 6, length]
    return [{"train": window(0, a), "test": window(a, b)} for a, b in itertools.pairwise(cuts)]


def compare(snap):
    results = {}
    for key, m in snap["config"]["members"].items():
        replay = Replay(snap, [key])
        book = replay.book
        book.update(
            total=m["budget"],
            reserve="0",
            exposure=m["budget"],
            pair_limit=m["budget"],
            loss=m["loss"],
            drawdown="100",
        )
        replay.run()
        results[key] = str(D(book["curve"][-1]["equity"]) - D(m["budget"]))
    return results
