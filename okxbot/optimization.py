"""Bounded chronological parameter search using only a report's saved inputs."""

from copy import deepcopy
from datetime import datetime
from itertools import product
from math import prod

from .backtest import day_start
from .performance import analyze, SHANGHAI, supported_report
from .replay_bundle import ENGINE_VERSION, FrozenMarket, decode, result_digest, run
from .strategy import BARS, DAY, UserError, boundary, number, operand_label, validate_strategy_rules


MAX_CANDIDATES = 30
MAX_EVALUATIONS = 120
MAX_REPLAY_BARS = 240_000


def parameters(strategy):
    for key, label in (("size_pct", "仓位比例 %"), ("stop_loss", "止损 %"), ("stop_gain", "止盈 %")):
        yield key, label, strategy[key]
    names = {"buy": "买入", "sell": "卖出", "short_open": "开空", "short_close": "平空"}
    labels = {"period": "周期", "fast_period": "快周期", "slow_period": "慢周期", "signal_period": "信号周期",
              "stddev": "标准差倍数", "multiplier": "指标倍数", "value": "阈值"}
    for section, name in names.items():
        if section not in strategy:
            continue
        for index, rule in enumerate(strategy[section]["rules"]):
            for side in ("left", "right"):
                operand = rule[side]
                for key, label in labels.items():
                    if key in operand:
                        path = f"{section}.{index}.{side}.{key}"
                        target = "右侧阈值" if key == "value" else f"{operand_label(operand)} · {label}"
                        yield path, f"{name}条件 {index + 1} · {target}", operand[key]


def integer(value, label, minimum, maximum):
    value = number(value, label, minimum, maximum)
    if int(value) != value:
        raise UserError(f"{label}必须为整数。")
    return int(value)


def candidates(strategy, axes):
    if not isinstance(axes, list) or not 1 <= len(axes) <= 2:
        raise UserError("请选择一至两项策略参数进行优化。")
    available = {key: value for key, _, value in parameters(strategy)}
    chosen = {}
    for axis in axes:
        if not isinstance(axis, dict) or not isinstance(axis.get("key"), str):
            raise UserError("参数网格格式有误。")
        key, values = axis["key"], axis.get("values")
        if key not in available or key in chosen or not isinstance(values, list) or not 1 <= len(values) <= MAX_CANDIDATES:
            raise UserError("请选择不同的有效参数并填写候选值。")
        chosen[key] = list(dict.fromkeys(number(value, "候选值", -1e12, 1e12) for value in values))
    if not 2 <= prod(map(len, chosen.values())) <= MAX_CANDIDATES:
        raise UserError(f"候选组合需有 2 至 {MAX_CANDIDATES} 个。")
    for values in product(*chosen.values()):
        variant = deepcopy(strategy)
        selected = dict(zip(chosen, values))
        for path, value in selected.items():
            if "." in path:
                section, index, side, key = path.split(".")
                variant[section]["rules"][int(index)][side][key] = value
            else:
                variant[path] = value
        try:
            rules = validate_strategy_rules(variant)
        except UserError as error:
            yield selected, None, 0, str(error)
            continue
        distance = sum(abs(value - available[key]) / max(1, abs(available[key])) for key, value in selected.items())
        yield selected, {**variant, **rules}, distance, None


class WindowMarket:
    """Read a subrange of frozen data. Calls cannot consult the exchange."""

    def __init__(self, calls):
        self.series = {}
        self.fixed = {}
        self.funding = None
        for call in calls:
            if "value" not in call:
                continue
            method, args, kwargs = call["method"], decode(call["args"]), decode(call["kwargs"])
            value = decode(call["value"])
            if method == "history":
                pair, bar, first, end = args
                self.series.setdefault((pair, bar, kwargs.get("price", "trade")), []).append((first, end, value))
            elif method == "sample_history":
                first, end = args
                self.series.setdefault(("sample", "", ""), []).append((first, end, value))
            elif method == "funding_history":
                self.funding = (*args, *value)
            else:
                self.fixed[method] = (args, value)

    def read_series(self, key, start, end):
        column = next((rows for first, last, rows in self.series.get(key, ()) if first <= start and end <= last), None)
        if column is None:
            raise UserError("原报告数据不足以覆盖本轮及候选指标预热。请把评估开始日后移，或缩小候选周期。")
        return [row for row in column if start <= row.ts < end]

    def history(self, pair, bar, start, end, price="trade"):
        return self.read_series((pair, bar, price), start, end)

    def funding_history(self, pair, start, end):
        if self.funding is None:
            raise UserError("原报告缺少资金费数据。")
        instrument, first, last, events, covered = self.funding
        if pair != instrument or start < first or end > last or not covered:
            raise UserError("原报告未覆盖评估窗口的资金费。")
        return [(ts, rate) for ts, rate in events if start <= ts < end], True

    def invoke(self, method, *args):
        if method == "sample_history":
            return self.read_series(("sample", "", ""), *args)
        return self.fixed_value(method, args)

    def fixed_value(self, method, args):
        saved = self.fixed.get(method)
        if saved is None or list(args) != saved[0]:
            raise UserError("原报告没有保存本轮所需的品种或交易规则。")
        return saved[1]

    def instrument(self, *args):
        return self.fixed_value("instrument", args)

    def historical_instrument(self, *args):
        return self.fixed_value("historical_instrument", args)

    def position_tiers(self, *args):
        return self.fixed_value("position_tiers", args)


def date_at(ts):
    return datetime.fromtimestamp(ts / 1000, SHANGHAI).date().isoformat()


def windows(first, end, raw):
    mode = raw.get("mode")
    if mode not in ("holdout", "rolling"):
        raise UserError("请选择一次样本外测试或滚动验证。")
    train = integer(raw.get("train_days"), "训练天数", 1, 3650) * DAY
    test = integer(raw.get("test_days"), "样本外天数", 1, 3650) * DAY
    default_start = end - train - test if mode == "holdout" else first
    start = day_start(raw["start"], "评估开始日") if raw.get("start") else default_start
    if start < first or start + train + test > end:
        raise UserError("完整历史天数不足。请扩大原回测日期，或缩短训练及样本外窗口。")
    bounds = []
    while start + train + test <= end:
        bounds.append((start, start + train, start + train + test))
        if mode == "holdout":
            break
        start += test
    if len(bounds) > 12:
        raise UserError("一次最多验证 12 个窗口。请增加样本外天数，或把评估开始日后移。")
    return bounds


def summarize_for_search(result, strategy):
    stats = analyze(dict(result, version={"strategy": strategy}))
    return {key: stats[key] for key in ("net_return_pct", "max_drawdown_pct", "closed_trades", "benchmark_pct")}


def frozen_strategy(report, bundle):
    if not supported_report(report):
        raise UserError("研究试验暂支持普通现货和加密货币永续。")
    provenance = report.get("provenance", {})
    if result_digest(bundle) != provenance.get("input_sha256"):
        raise UserError("回测数据包校验失败，无法运行参数优化。")
    original_result = {key: value for key, value in report.items()
                       if key not in ("id", "created", "version", "provenance")}
    if result_digest(original_result) != provenance.get("result_sha256"):
        raise UserError("原回测报告校验失败，无法运行参数优化。")
    strategy = decode(bundle["strategy"])
    if strategy != report["version"]["strategy"]:
        raise UserError("报告策略和输入数据包不同，无法运行参数优化。")
    return strategy


def cost_stress(report, bundle, raw):
    strategy = frozen_strategy(report, bundle)
    original = decode(bundle["settings"])
    original_fee = number(original.get("fee_pct"), "原手续费（%）", 0, 10)
    original_slip = number(original.get("slip_pct"), "原滑点（%）", 0, 10)
    fee_add = number(raw.get("fee_add"), "手续费增量（百分点）", 0, 10)
    slip_add = number(raw.get("slip_add"), "滑点增量（百分点）", 0, 10)
    if not (fee_add or slip_add):
        raise UserError("至少填写一项大于零的成本增量。")
    if original_fee + fee_add > 10 or original_slip + slip_add > 10:
        raise UserError("压力情景的总费率和总滑点分别不能超过 10%。")
    rows = []
    for label, fee, slip in (("原设置", 0, 0), ("只提高手续费", fee_add, 0),
                             ("只提高滑点", 0, slip_add), ("同时提高", fee_add, slip_add)):
        settings = dict(original)
        if fee:
            settings["fee_pct"] = original_fee + fee
        if slip:
            settings["slip_pct"] = original_slip + slip
        market = FrozenMarket(bundle["calls"])
        result = run(bundle["kind"], strategy, settings, market, bundle["as_of"], bundle["has_snapshot"],
                     legacy=not bundle.get("strict_market_data"))
        if next(market.calls, None) is not None:
            raise UserError("压力情景使用的数据量与原报告不同，无法确认可比性。")
        if not rows and result_digest(result) != report["provenance"]["result_sha256"]:
            raise UserError("原设置复算与保存结果不符，无法比较压力情景。")
        rows.append({"label": label, "fee_pct": original_fee + fee, "slip_pct": original_slip + slip,
                     "fees": result["metrics"]["fees"], **summarize_for_search(result, strategy)})
    return {"mode": "cost", "input_sha256": report["provenance"]["input_sha256"],
            "replay_engine": ENGINE_VERSION, "scenarios": rows}


def neighbor_candidates(values, results):
    neighbors = []
    for axis in values:
        aligned = [row for row in results if all(row["params"][key] == value
                   for key, value in values.items() if key != axis)]
        aligned.sort(key=lambda row: row["params"][axis])
        position = next(index for index, row in enumerate(aligned) if row["params"] == values)
        neighbors.extend(aligned[max(0, position - 1):position])
        neighbors.extend(aligned[position + 1:position + 2])
    return neighbors


def optimize(report, bundle, raw):
    if not isinstance(raw, dict):
        raise UserError("优化设置格式有误。")
    strategy = frozen_strategy(report, bundle)
    provenance = report["provenance"]
    step = BARS[strategy["bar"]][0]
    if step == DAY and min(integer(raw.get(key), label, 1, 3650) for key, label in
                           (("train_days", "训练天数"), ("test_days", "样本外天数"))) < 2:
        raise UserError("日线回测的训练和样本外窗口均至少需要两天。")
    first = report["candles"][0][0]
    last = report["candles"][-1][0] + step
    bounds = windows(boundary(first + DAY - 1, DAY), boundary(last, DAY), raw)
    grid = list(candidates(strategy, raw.get("axes")))
    if len(bounds) * (len(grid) + 2) > MAX_EVALUATIONS or sum(
            ((split - start) * len(grid) + 2 * (end - split)) // step
            for start, split, end in bounds) > MAX_REPLAY_BARS:
        raise UserError("这次优化计算量较大。请减少候选值、缩短窗口或提高 K 线周期。")
    objective = raw.get("objective", "risk_adjusted")
    if objective not in ("risk_adjusted", "return"):
        raise UserError("请选择有效的训练排序指标。")
    min_trades = integer(raw.get("min_trades", 2), "最少完成交易数", 1, 1000)
    market = WindowMarket(bundle["calls"])
    original = decode(bundle["settings"])

    def evaluate(variant, start, end):
        settings = dict(original, start=date_at(start), end=date_at(end - 1))
        result = run(bundle["kind"], variant, settings, market, min(end, bundle["as_of"]), False,
                     legacy=not bundle.get("strict_market_data"))
        return summarize_for_search(result, variant)

    folds = []
    for start, split, end in bounds:
        training = []
        rejected = []
        for values, variant, distance, error in grid:
            if not error:
                try:
                    stats = evaluate(variant, start, split)
                except UserError as exc:
                    error = str(exc)
            if error:
                rejected.append({"params": values, "score": None, "error": error})
                continue
            score = stats["net_return_pct"]
            if objective == "risk_adjusted":
                score -= stats["max_drawdown_pct"]
            eligible = (stats["closed_trades"] or 0) >= min_trades
            training.append((score if eligible else None, distance, values, stats, variant))
        ranked = sorted(training, key=lambda row: (row[0] is None, -(row[0] or 0), row[1], tuple(row[2].values())))
        candidates_view = [{"params": row[2], "score": row[0], **row[3]} for row in ranked] + rejected
        selected = None
        if ranked and ranked[0][0] is not None:
            _, _, values, fitted, variant = ranked[0]
            selected = {"params": values, "train": fitted, "test": evaluate(variant, split, end),
                        "neighbors": neighbor_candidates(values, candidates_view)}
        fold = {
            "train_start": date_at(start), "train_end": date_at(split - 1),
            "test_start": date_at(split), "test_end": date_at(end - 1),
            "selected": selected, "baseline": evaluate(strategy, split, end),
            "candidates": candidates_view,
        }
        folds.append(fold)
    tests = [fold["selected"]["test"]["net_return_pct"] if fold["selected"] else 0 for fold in folds]
    baselines = [fold["baseline"]["net_return_pct"] for fold in folds]
    tested = sum(fold["selected"] is not None for fold in folds)
    return {
        "mode": raw["mode"], "objective": objective, "min_trades": min_trades,
        "input_sha256": provenance["input_sha256"], "source_engine": provenance.get("engine_version"),
        "validation_version": 2, "replay_engine": ENGINE_VERSION,
        "axes": raw["axes"], "folds": folds, "tested_folds": tested, "positive_folds": sum(x > 0 for x in tests),
        "test_compound_pct": (prod(1 + x / 100 for x in tests) - 1) * 100 if tested else None,
        "baseline_compound_pct": (prod(1 + x / 100 for x in baselines) - 1) * 100,
    }
