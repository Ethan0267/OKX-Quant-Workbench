"""Performance attribution derived from existing reports without mutating them."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from math import sqrt
from statistics import fmean, stdev

from .strategy import BARS, DAY, boundary


ZERO = Decimal(0)
SHANGHAI = timezone(timedelta(hours=8))


def supported_report(report):
    settings = report["settings"]
    return not settings.get("market") or (settings.get("market") == "futures" and settings.get("catalog") == "SWAP")


def spot_round_trips(fills, minimum):
    if any("cash_change" not in fill or "quantity_after" not in fill or "quantity_exact" not in fill for fill in fills):
        return None, None
    quantity = basis = realized = net = ZERO
    completed = []
    for fill in fills:
        after = Decimal(fill["quantity_after"])
        cash = Decimal(fill["cash_change"])
        if fill["side"] == "buy":
            basis -= cash
        elif quantity > 0:
            cost = basis * min(quantity, Decimal(fill["quantity_exact"])) / quantity
            basis -= cost
            pnl = cash - cost
            realized += pnl
            net += pnl
            if after == ZERO or after < minimum:
                completed.append(net)
                net = ZERO
        quantity = after
    return completed, realized


def swap_round_trips(ledger):
    if ledger is None:
        return None, None
    positions = {}
    completed = []
    closed_at = {}
    realized = ZERO
    for row in ledger:
        direction, kind = row.get("direction"), row["type"]
        if kind in ("开多", "开空"):
            positions[direction] = (Decimal(row["quantity"]), Decimal(row["amount"]))
            continue
        if kind == "逐仓损失封顶调整" and direction in closed_at:
            ts, index = closed_at[direction]
            if row["ts"] == ts:
                adjustment = Decimal(row["amount"])
                completed[index] += adjustment
                realized += adjustment
            continue
        if direction not in positions:
            continue
        quantity, pnl = positions[direction]
        amount = Decimal(row["amount"])
        if kind in ("平仓", "强平"):
            quantity -= Decimal(row["quantity"])
        pnl += amount
        if quantity <= ZERO:
            closed_at[direction] = (row["ts"], len(completed))
            completed.append(pnl)
            realized += pnl
            del positions[direction]
        else:
            positions[direction] = (quantity, pnl)
    return completed, realized


def trade_statistics(trades):
    if trades is None:
        return {key: None for key in ("closed_trades", "wins", "losses", "win_rate_pct", "profit_factor",
                                      "average_win", "average_loss", "expectancy", "max_losing_streak")}
    wins = [value for value in trades if value > ZERO]
    losses = [value for value in trades if value < ZERO]
    streak = longest = 0
    for value in trades:
        streak = streak + 1 if value < ZERO else 0
        longest = max(longest, streak)
    gross_win, gross_loss = sum(wins), -sum(losses)
    return {
        "closed_trades": len(trades), "wins": len(wins), "losses": len(losses),
        "win_rate_pct": len(wins) / len(trades) * 100 if trades else None,
        "profit_factor": float(gross_win / gross_loss) if gross_loss else None,
        "average_win": float(gross_win / len(wins)) if wins else None,
        "average_loss": float(gross_loss / len(losses)) if losses else None,
        "expectancy": float(sum(trades) / len(trades)) if trades else None,
        "max_losing_streak": longest,
    }


def complete_day_returns(curve, first, initial):
    """Return only consecutive, fully observed Shanghai calendar days."""
    balances = {ts: value for ts, value in curve if ts == boundary(ts, DAY)}
    if first == boundary(first, DAY):
        balances[first] = initial
    return [(ts, balances[ts] / balances[ts - DAY] - 1)
            for ts in sorted(balances) if ts - DAY in balances and balances[ts - DAY] > 0]


def analyze(report):
    settings = report["settings"]
    swap = bool(settings.get("market"))
    step = BARS[report["version"]["strategy"]["bar"]][0]
    initial = float(settings["initial"])
    curve = [(row[0] + step, float(row[1])) for row in report["curve"]]
    first, last = report["curve"][0][0], curve[-1][0]
    metrics, fills = report["metrics"], report["fills"]
    final = float(metrics["final"])
    daily = complete_day_returns(curve, first, initial)
    returns = [value for _, value in daily]
    sharpe = sortino = None
    if len(returns) >= 2:
        std = stdev(returns)
        downside = sqrt(fmean(min(value, 0) ** 2 for value in returns))
        mean = fmean(returns)
        sharpe = sqrt(365) * mean / std if std > 1e-12 else None
        sortino = sqrt(365) * mean / downside if downside > 1e-12 else None
    days = (last - first) / DAY
    try:
        annualized = ((final / initial) ** (365 / days) - 1) * 100 if days >= 30 else None
    except OverflowError:
        annualized = None
    drawdown = float(metrics["drawdown_pct"])
    benchmark = ((report["candles"][-1][4] / report["candles"][0][1] - 1) * 100
                 if report["candles"] and report["candles"][0][1] > 0 else None)
    month_factors = {}
    for ts, value in daily:
        month = datetime.fromtimestamp((ts - 1) / 1000, SHANGHAI).strftime("%Y-%m")
        factor, count = month_factors.get(month, (1, 0))
        month_factors[month] = (factor * (1 + value), count + 1)
    if swap:
        trips, realized = swap_round_trips(report.get("ledger"))
    else:
        minimum = Decimal(str((settings.get("execution") or {}).get("minimum", 0)))
        trips, realized = spot_round_trips(fills, minimum)
    return {
        "net_return_pct": (final / initial - 1) * 100,
        "benchmark_pct": benchmark, "excess_return_pp": (final / initial - 1) * 100 - benchmark if benchmark is not None else None,
        "annualized_return_pct": annualized, "max_drawdown_pct": drawdown,
        "max_drawdown_days": longest_drawdown(curve, first, initial) / DAY,
        "sharpe": sharpe, "sortino": sortino,
        "calmar": annualized / drawdown if annualized is not None and drawdown > 0 else None,
        "daily_observations": len(returns), "fee_pct_initial": metrics["fees"] / initial * 100,
        "realized_trade_pnl": float(realized) if realized is not None else None,
        "closed_trade_pnl": float(sum(trips)) if trips is not None else None,
        "monthly": [{"month": key, "return_pct": (factor - 1) * 100, "days": count}
                    for key, (factor, count) in month_factors.items()],
        **trade_statistics(trips),
    }


def longest_drawdown(curve, first, initial):
    peak, peak_time = initial, first
    longest = 0
    underwater = False
    for ts, equity in curve:
        if equity < peak:
            underwater = True
        if underwater:
            longest = max(longest, ts - peak_time)
        if equity >= peak:
            peak, peak_time, underwater = equity, ts, False
    return longest
