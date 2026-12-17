"""Freeze the inputs observed by a backtest and reproduce it without OKX."""

from dataclasses import fields
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path

from .backtest import SAMPLE_INSTRUMENT, run_backtest, sample_candles
from .market_backtest import run_market_backtest
from .okx import ApiError, Instrument
from .strategy import Candle, UserError


SCHEMA_VERSION = 1
ENGINE_FILES = ("backtest.py", "market_backtest.py", "strategy.py", "execution.py", "okx.py")
MARKET_METHODS = frozenset({
    "history", "instrument", "historical_instrument", "stock_actions", "delivery_price",
    "position_tiers", "option_tick_bands", "funding_history", "daily_settlements",
})
INPUT_KEYS = frozenset({
    "source", "model", "start", "end", "initial", "fee_pct", "slip_pct", "fill_pct",
    "max_order", "max_position", "daily_loss", "market", "catalog", "pair", "bar", "direction",
    "margin_mode", "leverage", "position_mode", "borrow_pct", "exercise_fee_pct",
})
STRATEGY_KEYS = frozenset({
    "name", "pair", "bar", "market", "buy", "sell", "short_open", "short_close",
    "size_pct", "stop_gain", "stop_loss",
})
SERIES_LABELS = {
    "instrument": "现货品种规格",
    "historical_instrument": "合约品种规格",
    "position_tiers": "仓位档位",
    "option_tick_bands": "期权价格档位",
    "funding_history": "实付资金费",
    "daily_settlements": "每日结算",
    "delivery_price": "到期结算指数",
    "stock_actions": "公司行动",
    "sample_history": "内置样例 K 线（含预热）",
    "sample_instrument": "内置样例规格",
    "snapshot": "到期品种规格快照",
}


def result_digest(result):
    """Hash usable engine fields independently of JSON object key order."""
    canonical = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


def engine_version():
    folder = Path(__file__).resolve().parent
    sources = {name: sha256((folder / name).read_bytes()).hexdigest() for name in ENGINE_FILES}
    return "backtest-" + result_digest(sources)[:12]


ENGINE_VERSION = engine_version()


def encode(value):
    if isinstance(value, Decimal):
        return {"$decimal": str(value)}
    if isinstance(value, Candle):
        return {"$candle": [value.ts, value.open, value.high, value.low, value.close, value.volume]}
    if isinstance(value, Instrument):
        return {"$instrument": {field.name: encode(getattr(value, field.name)) for field in fields(value)}}
    if isinstance(value, (tuple, list)):
        return [encode(item) for item in value]
    if isinstance(value, dict):
        return {key: encode(item) for key, item in value.items()}
    return value


def decode(value):
    if isinstance(value, list):
        return [decode(item) for item in value]
    if isinstance(value, dict):
        if set(value) == {"$decimal"}:
            number = Decimal(value["$decimal"])
            if not number.is_finite():
                raise ValueError("nonfinite decimal")
            return number
        if set(value) == {"$candle"}:
            return Candle(*value["$candle"])
        if set(value) == {"$instrument"}:
            return Instrument(**decode(value["$instrument"]))
        return {key: decode(item) for key, item in value.items()}
    return value


def call_description(method, args, kwargs):
    return {"method": method, "args": encode(args), "kwargs": encode(kwargs)}


class CapturedMarket:
    def __init__(self, market, snapshot):
        self.market = market
        self.snapshot_provider = snapshot
        self.calls = []

    def invoke(self, method, *args, **kwargs):
        entry = call_description(method, args, kwargs)
        provider = {
            "sample_history": sample_candles,
            "sample_instrument": lambda: SAMPLE_INSTRUMENT,
            "snapshot": self.snapshot_provider,
        }.get(method)
        if provider is None:
            provider = getattr(self.market, method)
        try:
            value = provider(*args, **kwargs)
        except ApiError as error:
            self.calls.append({**entry, "api_error": error.code})
            raise
        self.calls.append({**entry, "value": encode(value)})
        return value

    def __getattr__(self, method):
        if method not in MARKET_METHODS:
            raise AttributeError(method)
        return lambda *args, **kwargs: self.invoke(method, *args, **kwargs)


class FrozenMarket:
    def __init__(self, calls):
        self.calls = iter(calls)

    def invoke(self, method, *args, **kwargs):
        call = next(self.calls, None)
        expected = call_description(method, args, kwargs)
        if not isinstance(call, dict) or any(call.get(key) != value for key, value in expected.items()):
            raise UserError("当前计算引擎请求的数据与已存数据包不同。请使用生成报告时的引擎版本复算。")
        if "api_error" in call:
            raise ApiError(call["api_error"])
        return decode(call["value"])

    def __getattr__(self, method):
        if method not in MARKET_METHODS:
            raise UserError("当前计算引擎需要数据包未记录的数据源。请使用生成报告时的引擎版本复算。")
        return lambda *args, **kwargs: self.invoke(method, *args, **kwargs)


def run(kind, strategy, settings, adapter, as_of, has_snapshot, *, legacy=False):
    if kind == "spot":
        return run_backtest(strategy, settings, adapter, as_of,
                            sample_history=lambda *args: adapter.invoke("sample_history", *args),
                            sample_instrument=lambda: adapter.invoke("sample_instrument"))
    if kind == "market":
        snapshot = (lambda *args: adapter.invoke("snapshot", *args)) if has_snapshot else None
        return run_market_backtest(strategy, settings, adapter, as_of, snapshot, legacy=legacy)
    raise UserError("数据包使用了无法识别的回测类型。")


def describe_series(calls):
    series = []
    for call in calls:
        if "value" not in call:
            continue
        method, value = call["method"], call["value"]
        if method == "history":
            source = {"trade": "成交 K 线（含预热）", "mark": "标记价 K 线", "index": "指数价 K 线"}
            pair, bar = call["args"][:2]
            label = f"{source[call['kwargs'].get('price', 'trade')]} · {pair} · {bar}"
        else:
            label = SERIES_LABELS[method]
        if method == "funding_history":
            count = len(value[0])
        elif isinstance(value, list):
            count = len(value)
        else:
            count = int(value is not None)
        series.append({"label": label, "count": count})
    return series


def capture_backtest(kind, strategy, settings, market, now, snapshot=None):
    adapter = CapturedMarket(market, snapshot)
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "engine_version": ENGINE_VERSION,
        "kind": kind,
        "strategy": encode({key: value for key, value in strategy.items() if key in STRATEGY_KEYS}),
        "settings": encode({key: value for key, value in settings.items() if key in INPUT_KEYS}),
        "as_of": now,
        "has_snapshot": snapshot is not None,
        "strict_market_data": True,
    }
    result = run(kind, decode(bundle["strategy"]), decode(bundle["settings"]), adapter, now, bundle["has_snapshot"])
    bundle["calls"] = adapter.calls
    provenance = {
        "schema_version": SCHEMA_VERSION, "engine_version": bundle["engine_version"],
        "strict_market_data": bundle["strict_market_data"],
        "as_of": now, "source": result["settings"]["source"],
        "input_sha256": result_digest(bundle), "data_sha256": result_digest(adapter.calls),
        "result_sha256": result_digest(result), "series": describe_series(adapter.calls),
    }
    return result, bundle, provenance


def verify_backtest(bundle, provenance):
    if (not isinstance(bundle, dict) or not isinstance(provenance, dict)
            or bundle.get("schema_version") != SCHEMA_VERSION
            or provenance.get("schema_version") != SCHEMA_VERSION):
        raise UserError("当前交易台无法读取这份回测数据包的格式。")
    try:
        if (result_digest(bundle) != provenance.get("input_sha256")
                or result_digest(bundle["calls"]) != provenance.get("data_sha256")
                or bundle["engine_version"] != provenance.get("engine_version")
                or bundle["as_of"] != provenance.get("as_of")):
            raise UserError("回测数据包校验失败，输入记录可能不完整或已改动。")
        adapter = FrozenMarket(bundle["calls"])
        result = run(bundle["kind"], decode(bundle["strategy"]), decode(bundle["settings"]), adapter,
                     bundle["as_of"], bundle["has_snapshot"], legacy=not bundle.get("strict_market_data"))
        if next(adapter.calls, None) is not None:
            raise UserError("当前计算引擎使用的数据与原报告不同，无法确认复算结果。")
        actual = result_digest(result)
        expected = provenance["result_sha256"]
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        raise UserError("回测数据包内容异常，无法完成复算。") from None
    return {"matched": actual == expected, "expected_sha256": expected, "actual_sha256": actual}
