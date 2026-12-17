"""Hand-computed performance and chronological selection regression tests."""

from decimal import Decimal
from math import sqrt
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from okxbot.backtest import day_start
from okxbot.optimization import cost_stress, optimize
from okxbot.performance import analyze, spot_round_trips, swap_round_trips
from okxbot.replay_bundle import capture_backtest
from okxbot.strategy import BARS, Candle, DAY, HOUR, UserError
from okxbot.web import App
from test_backtest_accounting import strategy
from test_market_backtest import CONFIG, CONTRACT, TIER, comparison


FIRST = day_start("2025-04-01", "开始日期")
END = FIRST + 6 * DAY
SPOT = dict(start="2025-04-01", end="2025-04-06", source="sample", model="open",
            initial=1000, fee_pct=0, slip_pct=0)
RULES = strategy(buy=comparison("gt", 115), sell=comparison("lt", 100), size_pct=100)
AXIS = "buy.0.right.value"
HOLDOUT = dict(mode="holdout", start="2025-04-01", objective="return", train_days=1, test_days=1, min_trades=1,
               axes=[{"key": AXIS, "values": [105, 115]}])


def path(bad_days, start, end, step=HOUR):
    rows = []
    for ts in range(start, end, step):
        day, offset = divmod(ts - FIRST, DAY)
        hour = offset // HOUR
        opening = {0: 110, 1: 100, 2: 60 if day in bad_days else 110,
                   3: 90, 4: 100, 5: 110}.get(hour, 90)
        closing = {0: 110, 3: 120}.get(hour, 90)
        rows.append(Candle(ts, opening, max(opening, closing), min(opening, closing), closing, 10000))
    return rows


def sample(bad_days):
    loader = lambda start, end: path(bad_days, start, end)
    with patch("okxbot.replay_bundle.sample_candles", side_effect=loader):
        result, bundle, provenance = capture_backtest("spot", RULES, SPOT, object(), END)
    return dict(result, version={"strategy": RULES}, provenance=provenance), bundle


class PerpetualMarket:
    def historical_instrument(self, *args):
        return CONTRACT

    def position_tiers(self, *args):
        return [TIER]

    def history(self, pair, bar, start, end, price="trade"):
        return path({1, 3}, start, end, BARS[bar][0])

    def funding_history(self, pair, start, end):
        return [], True


class PerformanceTests(TestCase):
    def test_daily_ratios_monthly_and_duration_hand_calculation(self):
        report = {
            "version": {"strategy": {"bar": "1D"}}, "settings": {"initial": 100},
            "curve": [[FIRST + d * DAY, equity] for d, equity in enumerate([110, 99, 108.9])],
            "candles": [[FIRST, 100, 110, 100, 110], [FIRST + 2 * DAY, 100, 110, 100, 110]],
            "metrics": {"final": 108.9, "fees": 1, "drawdown_pct": 10}, "fills": [],
        }
        metrics = analyze(report)
        self.assertAlmostEqual(metrics["net_return_pct"], 8.9)
        self.assertAlmostEqual(metrics["benchmark_pct"], 10)
        self.assertAlmostEqual(metrics["excess_return_pp"], -1.1)
        self.assertAlmostEqual(metrics["sharpe"], sqrt(365 / 12))
        self.assertAlmostEqual(metrics["sortino"], sqrt(365 / 3))
        self.assertEqual(metrics["max_drawdown_days"], 2)
        self.assertEqual(metrics["monthly"][0]["days"], 3)
        self.assertAlmostEqual(metrics["monthly"][0]["return_pct"], 8.9)
        self.assertIsNone(metrics["annualized_return_pct"])
        self.assertIsNone(metrics["profit_factor"])

    def test_partial_spot_exits_group_one_trade_with_fee_and_remaining_dust(self):
        data = [
            {"side": "buy", "quantity_exact": "1", "quantity_after": ".99", "cash_change": "-100"},
            {"side": "sell", "quantity_exact": ".49", "quantity_after": ".50", "cash_change": "53"},
            {"side": "sell", "quantity_exact": ".499", "quantity_after": ".001", "cash_change": "54"},
        ]
        trips, realized = spot_round_trips(data, Decimal(".01"))
        expected = Decimal(107) - Decimal("100") * Decimal(".989") / Decimal(".99")
        self.assertEqual(len(trips), 1)
        self.assertAlmostEqual(float(realized), float(expected))

    def test_perpetual_trades_account_for_fees_funding_and_isolated_adjustment(self):
        rows = [
            dict(type="开多", direction=1, amount="-2", quantity="2", ts=1),
            dict(type="资金费", direction=1, amount="-1", ts=2),
            dict(type="平仓", direction=1, amount="10", quantity="1", ts=3),
            dict(type="强平", direction=1, amount="-16", quantity="1", ts=4),
            dict(type="逐仓损失封顶调整", direction=1, amount="4", ts=4),
            dict(type="全仓余额封底调整", amount="8", ts=4),
        ]
        self.assertEqual(swap_round_trips(rows), ([Decimal(-5)], Decimal(-5)))


class OptimizationTests(TestCase):
    def test_cost_stress_replays_four_hand_calculated_spot_scenarios(self):
        settings = dict(SPOT, end=SPOT["start"], fee_pct="0", slip_pct="0")
        with patch("okxbot.replay_bundle.sample_candles", side_effect=lambda start, end: path(set(), start, end)):
            result, bundle, provenance = capture_backtest("spot", RULES, settings, object(), END)
        report = dict(result, version={"strategy": RULES}, provenance=provenance)
        scenarios = cost_stress(report, bundle, {"fee_add": 1, "slip_add": 2})["scenarios"]
        for row in scenarios:
            f = Decimal(str(row["fee_pct"])) / 100
            s = Decimal(str(row["slip_pct"])) / 100
            factor = Decimal("1.1") * (1 - f) * (1 - s) / ((1 + f) * (1 + s))
            self.assertAlmostEqual(row["net_return_pct"], float((factor - 1) * 100))
            self.assertEqual(row["closed_trades"], 1)

    def test_adjacent_training_candidates_and_invalid_rows_are_kept(self):
        report, bundle = sample(set())
        settings = dict(HOLDOUT, axes=[{"key": "size_pct", "values": [50, 100, 110]}])
        fold = optimize(report, bundle, settings)["folds"][0]
        self.assertEqual(fold["selected"]["params"], {"size_pct": 100})
        self.assertEqual([row["params"]["size_pct"] for row in fold["selected"]["neighbors"]], [50, 110])
        self.assertIn("开仓比例", fold["selected"]["neighbors"][-1]["error"])
        self.assertTrue(all("test" not in row for row in fold["candidates"]))

    def test_holdout_never_changes_the_fit_even_if_test_prices_change(self):
        for bad_days, expected in (({1}, -34), (set(), 21)):
            report, bundle = sample(bad_days)
            result = optimize(report, bundle, HOLDOUT)
            fold = result["folds"][0]
            self.assertEqual(fold["selected"]["params"], {AXIS: 105})
            self.assertAlmostEqual(fold["selected"]["train"]["net_return_pct"], 21)
            self.assertAlmostEqual(fold["selected"]["test"]["net_return_pct"], expected)
            self.assertAlmostEqual(fold["baseline"]["net_return_pct"], 10)
            self.assertTrue(all("test" not in item for item in fold["candidates"]))

    def test_rolling_uses_nonoverlapping_tests_and_compounds(self):
        report, bundle = sample({1, 3})
        result = optimize(report, bundle, dict(HOLDOUT, mode="rolling"))
        folds = result["folds"]
        self.assertEqual([fold["selected"]["params"][AXIS] for fold in folds], [105, 115, 105, 115, 105])
        self.assertTrue(all(fold["train_end"] < fold["test_start"] for fold in folds))
        self.assertTrue(all(a["test_end"] < b["test_start"] for a, b in zip(folds, folds[1:])))
        self.assertAlmostEqual(result["test_compound_pct"], (.66 * 1.10 * .66 * 1.10 * 1.21 - 1) * 100)
        self.assertEqual(result["positive_folds"], 3)
        dropped = optimize(report, bundle, dict(HOLDOUT, min_trades=5))
        self.assertIsNone(dropped["folds"][0]["selected"])
        self.assertIsNone(dropped["test_compound_pct"])

    def test_perpetual_market_can_replay_frozen_windows(self):
        rules = dict(RULES, market="futures", pair="BTC-USDT-SWAP")
        settings = dict(CONFIG, start=SPOT["start"], end=SPOT["end"], initial=1000, direction="long",
                        market="futures", catalog="SWAP", leverage=1)
        raw, bundle, provenance = capture_backtest("market", rules, settings, PerpetualMarket(), END)
        report = dict(raw, version={"strategy": rules}, provenance=provenance)
        result = optimize(report, bundle, HOLDOUT)
        fold = result["folds"][0]
        self.assertEqual(fold["selected"]["params"], {AXIS: 105})
        # 10 contracts make 100, then 11 contracts make 110. In test the first
        # 10 lose 400, then 6 contracts make 60.
        self.assertAlmostEqual(fold["selected"]["test"]["net_return_pct"], -34)
        self.assertEqual(fold["selected"]["test"]["closed_trades"], 2)
        stress = cost_stress(report, bundle, {"fee_add": ".1", "slip_add": ".1"})["scenarios"]
        self.assertAlmostEqual(stress[0]["net_return_pct"], analyze(report)["net_return_pct"])
        self.assertGreater(stress[1]["fees"], stress[0]["fees"])
        self.assertLess(stress[3]["net_return_pct"], stress[0]["net_return_pct"])

    def test_perpetual_holdout_includes_a_frozen_funding_event(self):
        class WithFunding(PerpetualMarket):
            def funding_history(self, pair, start, end):
                return [(FIRST + DAY + 2 * HOUR, Decimal(".01"))], True

        rules = dict(RULES, market="futures", pair="BTC-USDT-SWAP")
        settings = dict(CONFIG, start=SPOT["start"], end=SPOT["end"], initial=1000, direction="long",
                        market="futures", catalog="SWAP", leverage=1)
        raw, bundle, provenance = capture_backtest("market", rules, settings, WithFunding(), END)
        report = dict(raw, version={"strategy": rules}, provenance=provenance)
        fold = optimize(report, bundle, HOLDOUT)["folds"][0]
        self.assertEqual(fold["selected"]["params"], {AXIS: 105})
        # 1,000 - 6 funding - 400 realized loss = 594. The next trade
        # opens 5 contracts at 100 and closes at 110, leaving 644.
        self.assertAlmostEqual(fold["selected"]["test"]["net_return_pct"], -35.6)
        self.assertAlmostEqual(fold["baseline"]["net_return_pct"], 10)

    def test_out_of_range_overlarge_or_corrupt_experiments_rejected(self):
        report, bundle = sample(set())
        with self.assertRaisesRegex(UserError, "历史天数"):
            optimize(report, bundle, dict(HOLDOUT, test_days=10))
        with self.assertRaisesRegex(UserError, "候选"):
            optimize(report, bundle, dict(HOLDOUT, axes=[{"key": AXIS, "values": list(range(31))}]))
        with self.assertRaisesRegex(UserError, "校验"):
            optimize(report, dict(bundle, as_of=0), HOLDOUT)

    def test_web_saves_experiments_and_keeps_old_verification_intact(self):
        with TemporaryDirectory() as directory:
            app = App(directory, market=object(), vault=object(), clock=lambda: END)
            version = app.store.save(RULES, None, FIRST)
            loader = lambda start, end: path({1}, start, end)
            with patch("okxbot.replay_bundle.sample_candles", side_effect=loader):
                report = app.run_report(version, SPOT)
            base = f"/api/backtests/{report['id']}"
            self.assertEqual(app.api("GET", base + "/performance", {})[0], 200)
            self.assertEqual(app.api("GET", base + "/experiments", {}), (200, []))
            status, experiment = app.api("POST", base + "/experiments", HOLDOUT)
            self.assertEqual(status, 200)
            reduced = App(directory, market=object(), vault=object(), clock=lambda: END)
            self.assertEqual(reduced.api("GET", base + "/experiments/" + experiment["id"], {}),
                             (200, experiment))
            self.assertTrue(reduced.verify_report(report["id"])["matched"])
            status, failed = app.api("POST", base + "/experiments", dict(HOLDOUT, test_days=100))
            self.assertEqual((status, failed["outcome"]), (200, "failed"))
            self.assertIn("历史天数", failed["error"])
            self.assertEqual(reduced.api("GET", base + "/experiments/" + failed["id"], {}), (200, failed))
