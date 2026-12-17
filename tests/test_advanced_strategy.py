"""Hand-calculated indicator cases and the AI draft-to-backtest workflow."""

from dataclasses import replace
from decimal import Decimal
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from okxbot.backtest import SAMPLE_INSTRUMENT, day_start
from okxbot.strategy import BARS, EXAMPLE, HOUR, Candle, Signals, UserError, confirmation_bars, validate_strategy_rules
from okxbot.web import App
from test_market_backtest import CONTRACT, TIER
from test_workbench import Vault


DATE = "2025-04-01"
FIRST = day_start(DATE, "开始日期")
MACD = {"fast_period": 2, "slow_period": 3, "signal_period": 2}


def operand(kind, **params):
    return {"kind": kind, **params}


def rule(left, right, op="gt"):
    if not isinstance(right, dict):
        right = operand("constant", value=right)
    return {"left": left, "op": op, "right": right}


def rules_for(*conditions, bar="1H"):
    return dict(EXAMPLE, name="指标验收", bar=bar, buy={"match": "all", "rules": list(conditions)},
                sell={"match": "all", "rules": [rule(operand("close"), 90)]}, stop_gain=0, stop_loss=0)


def price_candle(ts, close, volume=10):
    return Candle(ts, close, close, close, close, volume)


class IndicatorTests(TestCase):
    def series(self, candles, *operands):
        strategy = rules_for(*(rule(indicator, -1) for indicator in operands))
        strategy = dict(validate_strategy_rules(strategy), bar=strategy["bar"])
        signal = Signals(strategy, candles)
        return [signal.series[signal.key(condition["left"])] for condition in strategy["buy"]["rules"]]

    def test_macd_with_sma_seeds_matches_hand_computed_fractions(self):
        candles = [price_candle(FIRST + i * HOUR, price) for i, price in enumerate((1, 2, 4, 8, 16))]
        macd, signal, histogram = self.series(
            candles, *(operand(kind, **MACD) for kind in ("MACD", "MACD_SIGNAL", "MACD_HIST")))
        # At the third close EMA2=19/6, EMA3=7/3, and DIF=5/6.
        self.assertEqual(macd[:2], [None, None])
        self.assertAlmostEqual(macd[2], 5 / 6)
        # The next DIF is 11/9, so the signal seed averages 5/6 and 11/9.
        self.assertEqual(signal[:3], [None] * 3)
        self.assertEqual(histogram[:3], [None] * 3)
        self.assertAlmostEqual(macd[3], 11 / 9)
        self.assertAlmostEqual(signal[3], 37 / 36)
        self.assertAlmostEqual(histogram[3], 7 / 36)
        self.assertAlmostEqual(macd[4], 239 / 108)
        self.assertAlmostEqual(signal[4], 589 / 324)
        self.assertAlmostEqual(histogram[4], 32 / 81)

    def test_bollinger_uses_population_standard_deviation(self):
        candles = [price_candle(FIRST + i * HOUR, price) for i, price in enumerate((1, 3, 5))]
        upper, middle, lower = self.series(
            candles, *(operand(kind, period=2, stddev=2) for kind in ("BOLL_UPPER", "BOLL_MIDDLE", "BOLL_LOWER")))
        self.assertEqual(upper, [None, 4, 6])
        self.assertEqual(middle, [None, 2, 4])
        self.assertEqual(lower, [None, 0, 2])

    def test_atr_uses_previous_close_for_gap_and_wilder_smoothing(self):
        candles = [Candle(FIRST + i * HOUR, opening, high, low, close, 10)
                   for i, (opening, high, low, close) in enumerate(
                       ((10, 12, 9, 11), (15, 16, 14, 15), (15, 16, 15, 15), (9, 9, 8, 8)))]
        # True range 3, 5, 1, 7. The seed is 4, then (4 + 1) / 2 and (2.5 + 7) / 2.
        [atr] = self.series(candles, operand("ATR", period=2))
        self.assertEqual(atr, [None, 4, 2.5, 4.75])

    def test_volume_uses_observed_values_and_scales_rolling_average(self):
        candles = [price_candle(FIRST + i * HOUR, 10, volume) for i, volume in enumerate((10, 30, 100, 0))]
        average = operand("VOLUME_SMA", period=2, multiplier=1.5)
        volume, scaled = self.series(candles, operand("VOLUME"), average)
        self.assertEqual(volume, [10, 30, 100, 0])
        self.assertEqual(scaled, [None, 30, 97.5, 75])
        config = rules_for(rule(operand("VOLUME"), average))
        signals = Signals(dict(validate_strategy_rules(config), bar="1H"), candles)
        self.assertIsNone(signals.at(1))
        self.assertIsNotNone(signals.at(2))

    def test_volume_rule_rejects_missing_volume_instead_of_treating_it_as_zero(self):
        candles = [price_candle(FIRST, 10), price_candle(FIRST + HOUR, 10, volume=None)]
        with self.assertRaisesRegex(UserError, "成交量"):
            self.series(candles, operand("VOLUME_SMA", period=2))

    def test_rejects_invalid_indicator_parameters_and_accepts_signed_threshold(self):
        accepted = validate_strategy_rules(rules_for(rule(operand("MACD_HIST", **MACD), -0.5)))
        self.assertEqual(accepted["buy"]["rules"][0]["right"]["value"], -0.5)
        for bad in (operand("MACD", **dict(MACD, fast_period=3)),
                    operand("BOLL_LOWER", period=2, stddev=0),
                    operand("ATR", period=2.5),
                    operand("EMA", period=2, bar="2H")):
            with self.subTest(bad=bad), self.assertRaises(UserError):
                validate_strategy_rules(rules_for(rule(bad, 0)))
        with self.assertRaises(UserError):
            confirmation_bars(rules_for(rule(operand("close", bar="15m"), 100), bar="1H"))

    def test_higher_close_is_available_at_its_close_and_cross_occurs_only_once(self):
        low_step = BARS["15m"][0]
        candles = [price_candle(FIRST + i * low_step, 100) for i in range(8)]
        higher = [price_candle(FIRST + offset * HOUR, close) for offset, close in ((-1, 90), (0, 110), (1, 80))]
        config = rules_for(rule(operand("close", bar="1H"), 100, "cross_up"), bar="15m")
        clean = dict(validate_strategy_rules(config), bar="15m")
        signal = Signals(clean, candles, higher={"1H": higher})
        [buy_rule] = clean["buy"]["rules"]
        self.assertEqual(signal.series[signal.key(buy_rule["left"])], [90] * 3 + [110] * 4 + [80])
        self.assertEqual([i for i in range(len(candles)) if signal.at(i)], [3])
        changed = [higher[0], price_candle(higher[1].ts, 95), higher[2]]
        changed_signal = Signals(clean, candles, higher={"1H": changed})
        self.assertEqual([signal.at(i) for i in range(3)], [changed_signal.at(i) for i in range(3)])


class AdvancedMarket:
    def __init__(self):
        self.history_calls = []
        self.omit_confirmation = False

    def historical_instrument(self, kind, pair, family):
        return CONTRACT

    def position_tiers(self, kind, mode, spec):
        return [TIER]

    def funding_history(self, pair, start, end):
        return [], True

    def instrument(self, pair):
        base, quote = pair.split("-")
        return replace(SAMPLE_INSTRUMENT, base=base, quote=quote)

    @staticmethod
    def hourly(ts):
        hour = (ts - FIRST) // HOUR
        price = {3: 120, 5: 110}.get(hour, 100)
        return Candle(ts, price, price + 1, price - 1, price, 1000 if hour == 3 else 100)

    def history(self, pair, bar, start, end, price="trade"):
        self.history_calls.append((pair, bar, start, end, price))
        if bar == "4H":
            rows = []
            for ts in range(start, end, 4 * HOUR):
                if self.omit_confirmation and ts == FIRST:
                    continue
                hourly = [self.hourly(ts + step * HOUR) for step in range(4)]
                rows.append(Candle(ts, hourly[0].open, max(c.high for c in hourly), min(c.low for c in hourly),
                                   hourly[-1].close, sum(c.volume for c in hourly)))
            return rows
        if bar != "1H":
            raise AssertionError(f"unexpected fixture timeframe {bar}")
        return [self.hourly(ts) for ts in range(start, end, HOUR)]


class ResearchIndicatorWorkflowTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.market = AdvancedMarket()
        self.plan_calls = []
        self.clock = lambda: FIRST + 8 * HOUR

        def plan(model, context, messages):
            self.plan_calls.append((context, messages))
            return {"action": "strategy", "reply": "等待四小时确认，再判断指标和成交量。", "assumptions": [],
                    "strategy": rules_for(
                        rule(operand("close", bar="4H"), 110),
                        rule(operand("MACD_HIST", **MACD), -1),
                        rule(operand("ATR", period=2), 1),
                        rule(operand("close"), operand("BOLL_LOWER", period=2, stddev=2)),
                        rule(operand("VOLUME"), operand("VOLUME_SMA", period=2, multiplier=1.5)))}

        self.app = App(self.temp.name, market=self.market, clock=self.clock, vault=Vault(),
                       research_provider=lambda key: SimpleNamespace(plan=plan))
        code, body = self.request(self.app, "POST", "/api/research/settings", {"key": "test-key"})
        self.assertEqual(code, 200, body)
        code, response = self.request(self.app, "POST", "/api/research/chat", {
            "idea": "用已收盘的四小时线确认，比较 MACD、布林带、ATR 和放量。"})
        self.assertEqual(code, 200, response)
        self.draft = response["draft"]["strategy"]
        self.settings = {"pair": "ETH-USDT", "bar": "1H", "start": DATE, "end": DATE,
                         "initial": 1000, "fee_pct": 0, "slip_pct": 0}

    @staticmethod
    def request(app, method, path, data=None):
        status, _, serialized = app.response(method, path, data)
        return status, json.loads(serialized)

    def run_right(self, settings=None):
        return self.request(self.app, "POST", "/api/research/backtest", {
            "strategy": self.draft, "settings": self.settings if settings is None else settings})

    def test_ai_draft_runs_with_manual_right_panel_settings_and_replays_offline(self):
        self.assertNotIn("pair", self.draft)
        self.assertNotIn("bar", self.draft)
        self.assertEqual(self.market.history_calls, [])
        code, body = self.run_right()
        self.assertEqual(code, 200, body)
        self.assertEqual(body["version"]["strategy"]["pair"], "ETH-USDT")
        self.assertEqual(body["version"]["strategy"]["bar"], "1H")
        self.assertEqual(body["version"]["strategy"]["market"], "spot")
        version_id = body["version"]["id"]
        self.assertNotIn(version_id, {version["id"] for version in self.app.bootstrap()["versions"]})
        with self.assertRaisesRegex(UserError, "普通现货"):
            self.app.trader.configuration("live", {"version": version_id})
        code, response = self.request(self.app, "POST", "/api/versions", {
            "strategy": dict(self.draft, pair="ETH-USDT", bar="1H")})
        self.assertEqual(code, 400, response)
        path = f"/api/backtests/{body['report']['id']}"
        code, report = self.request(self.app, "GET", path)
        self.assertEqual(code, 200, report)
        buy, sell = report["fills"]
        self.assertEqual((buy["signal_ts"], buy["ts"], sell["ts"]),
                         (FIRST + 4 * HOUR, FIRST + 4 * HOUR, FIRST + 5 * HOUR))
        # 30% of 1,000 at a 100.25 buy limit gives 2.992518 units after quantity rounding.
        self.assertEqual(Decimal(buy["quantity_exact"]), Decimal("2.992518"))
        self.assertEqual(Decimal(report["metrics"]["cash_final"]), Decimal("1029.92518"))
        self.assertEqual({(pair, bar) for pair, bar, _, _, _ in self.market.history_calls},
                         {("ETH-USDT", "1H"), ("ETH-USDT", "4H")})
        self.assertTrue(any("4H" in entry["label"] for entry in report["provenance"]["series"]))
        restarted = App(self.temp.name, market=object(), clock=self.clock, vault=Vault())
        code, checked = self.request(restarted, "POST", f"{path}/verify", {})
        self.assertEqual(code, 200, checked)
        self.assertTrue(checked["matched"])

    def test_right_panel_rejects_missing_higher_data(self):
        self.market.omit_confirmation = True
        code, response = self.run_right()
        self.assertEqual(code, 400, response)
        self.assertIn("4", response["error"])
        self.assertFalse(self.app.store.backtests())

    def test_right_panel_rejects_lower_confirmation_than_selected_base(self):
        code, response = self.run_right(dict(self.settings, bar="1D"))
        self.assertEqual(code, 400, response)
        self.assertIn("周期", response["error"])
        self.assertEqual(self.market.history_calls, [])
        self.assertFalse(self.app.store.backtests())

    def test_same_advanced_rules_run_a_perpetual_on_right(self):
        settings = dict(self.settings, pair="ETH-USDT-SWAP", market="futures", catalog="SWAP",
                        direction="long", margin_mode="isolated", leverage=2)
        code, body = self.run_right(settings)
        self.assertEqual(code, 200, body)
        path = f"/api/backtests/{body['report']['id']}"
        code, report = self.request(self.app, "GET", path)
        self.assertEqual(code, 200, report)
        buy, sell = report["fills"]
        self.assertEqual((buy["ts"], sell["ts"]), (FIRST + 4 * HOUR, FIRST + 5 * HOUR))
        self.assertEqual((buy["quantity"], sell["quantity"]), (6, 6))
        self.assertEqual(Decimal(report["metrics"]["cash_final"]), Decimal("1060"))
        code, checked = self.request(self.app, "POST", f"{path}/verify", {})
        self.assertEqual(code, 200, checked)
        self.assertTrue(checked["matched"])
