"""Close-to-close portfolio attribution. Fees are already in net equity."""

from collections import defaultdict
from decimal import Decimal as D
from itertools import combinations
from math import isfinite, sqrt
from statistics import correlation, fmean, stdev

from .performance import complete_day_returns
from .portfolio import require
from .strategy import DAY


def metrics(book):
    curve = book["curve"]
    initial = D(book["total"])
    end = curve[-1]
    final = D(end["equity"])
    peak = left = right = curve[0]
    dd = D(0)
    for row in curve:
        require(
            sum(map(D, row["values"].values()), D(book["reserve"])) == D(row["equity"]), "权益无法复算。"
        )
        if D(row["equity"]) > D(peak["equity"]):
            peak = row
        drop = 1 - D(row["equity"]) / D(peak["equity"])
        if drop > dd:
            dd, left, right = drop, peak, row
    fees = defaultdict(D)
    slips = defaultdict(D)
    for bill in book["bills"].values():
        order = book["orders"][bill["order"]]
        key = order["owner"]
        px = D(bill["price"])
        fees[key] += D(bill["fee"]) * (px if bill["base"] else 1)
        slips[key] += (px - D(order["opening"])) * D(bill["qty"]) * (1 if order["side"] == "buy" else -1)

    def daily(read):
        return [
            v
            for _, v in complete_day_returns(
                [(p["ts"], float(read(p))) for p in curve], curve[0]["ts"], float(read(curve[0]))
            )
        ]

    parts = {}
    series = {}
    by_pair = defaultdict(D)
    for k, m in book["members"].items():
        pnl = D(end["values"][k]) - D(m["budget"])
        parts[k] = {
            "pnl": str(pnl),
            "contribution": float(pnl / initial * 100),
            "decline": str(D(right["values"][k]) - D(left["values"][k])),
            "fees": str(fees[k]),
            "slip": str(slips[k]),
        }
        series[k] = daily(lambda p, k=k: p["values"][k])
        by_pair[m["strategy"]["pair"]] += D(end["invested"][k])
    corr = {}
    for a, b in combinations(series, 2):
        x, y = series[a], series[b]
        corr[a + "/" + b] = (
            correlation(x, y) if len(x) == len(y) >= 3 and min(stdev(x), stdev(y)) > 1e-12 else None
        )
    returns = daily(lambda p: p["equity"])
    vol = sharpe = sortino = annual = None
    if len(returns) >= 2:
        sd = stdev(returns)
        vol = sd * sqrt(365) * 100
        downside = sqrt(fmean(min(v, 0) ** 2 for v in returns))
        if sd > 1e-12:
            sharpe = fmean(returns) * sqrt(365) / sd
        if downside > 1e-12:
            sortino = fmean(returns) * sqrt(365) / downside
    days = (end["ts"] - curve[0]["ts"]) / DAY
    if days >= 30:
        try:
            value = (float(final / initial) ** (365 / days) - 1) * 100
            if isfinite(value):
                annual = value
        except OverflowError:
            pass
    return {
        "final": str(final),
        "net": float((final / initial - 1) * 100),
        "drawdown": float(dd * 100),
        "peak": left["ts"],
        "trough": right["ts"],
        "parts": parts,
        "correlation": corr,
        "days": len(returns),
        "volatility": vol,
        "annual": annual,
        "sharpe": sharpe,
        "sortino": sortino,
        "calmar": annual / float(dd * 100) if dd and annual is not None else None,
        "usage": float(sum(by_pair.values()) / final * 100) if final else None,
        "concentration": float(max(by_pair.values()) / final * 100) if final else None,
        "fees": str(sum(fees.values())),
        "slip": str(sum(slips.values())),
    }
