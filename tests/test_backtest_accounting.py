"""Hand-calculated cases for the spot and perpetual replay models."""

from dataclasses import replace
from decimal import Decimal as D
from unittest import TestCase

from okxbot.backtest import SAMPLE_INSTRUMENT, SimulatedIOC, day_start, run_backtest, simulate
from okxbot.market_backtest import Product, replay, run_market_backtest
from okxbot.okx import OKX
from okxbot.strategy import Candle, DAY, EXAMPLE, HOUR, UserError
from test_market_backtest import CONFIG, CONTRACT, TIER, comparison


def strategy(**changes):
    rules = dict(EXAMPLE, bar="1H", buy=comparison("gt", 0), sell=comparison("lt", 0),
                 size_pct=30, stop_loss=0, stop_gain=0)
    rules.update(changes)
    return rules


def candle(hour, price=100, volume=100, low=None):
    return Candle(hour * HOUR, price, price, price if low is None else low, price, volume)


def swap(candles, setup, risk=None, rules=None, funding=(), spec=CONTRACT):
    marks = {row.ts: row for row in (candles if risk is None else risk)}
    rules = rules or strategy()
    step = HOUR if rules["bar"] == "1H" else 4 * HOUR
    return replay(rules, candles, 0, candles[-1].ts + step, Product(spec, "SWAP", "futures", setup, [TIER]),
                  setup, {row.ts: marks[row.ts] for row in candles}, {}, funding, risk_marks=marks)


class SpotAccountingTests(TestCase):
    def test_prior_liquidity_and_received_currency_fee(self):
        settings = strategy(size_pct=100, sell=comparison("gt", 0))
        execution = SimulatedIOC(SAMPLE_INSTRUMENT, D(1), D(1000), D(1000), D(1000))
        for volume in (10, 10000):
            candles = [candle(0, volume=10), candle(1, volume=volume), candle(2, 110)]
            report = simulate(settings, candles, 0, 3 * HOUR, 1000, .01, 0, execution, volume_model=True)
            buy, sell = report["fills"]
            self.assertEqual((D(buy["quantity_exact"]), D(buy["fee_exact"]), buy["fee_currency"]),
                             (D(1), D(".01"), "BTC"))
            self.assertEqual(D(buy["cash_after"]), D(900))
            self.assertEqual(D(sell["quantity_exact"]), D(".99"))
            self.assertEqual((D(sell["fee_exact"]), sell["fee_currency"]), (D("1.089"), "USDT"))
            self.assertEqual(D(report["metrics"]["cash_final"]), D("1007.811"))
            self.assertAlmostEqual(report["metrics"]["fees"], 2.089)

    def test_zero_trade_no_fill_and_usd_limit_uses_historical_exchange_rate(self):
        execution = SimulatedIOC(replace(SAMPLE_INSTRUMENT, max_usd=D(20)), D(1), D(1000), D(1000), D(1000))
        marks = {i * HOUR: D(2) for i in range(3)}
        candles = [candle(0), candle(1, volume=0), candle(2)]
        report = simulate(strategy(), candles, 0, 3 * HOUR, 1000, 0, 0, execution, marks, volume_model=True)
        self.assertEqual(report["metrics"]["unfilled"], 2)
        candles[1] = candle(1)
        report = simulate(strategy(), candles, 0, 3 * HOUR, 1000, 0, 0, execution, marks, volume_model=True)
        self.assertEqual(D(report["fills"][0]["quantity_exact"]), D("0.099750"))

    def test_missing_spot_warmup_or_trade_data_is_rejected(self):
        settings = dict(start="2025-04-01", end="2025-04-01", initial=1000, fee_pct=0, slip_pct=0, source="okx")
        first = day_start(settings["start"], "开始日期")

        class MissingSpot:
            def history(self, pair, bar, start, end):
                return [replace(candle(ts // HOUR), volume=100) for ts in range(start, end, HOUR)
                        if ts != self.missing]

        client = MissingSpot()
        for ts in (first - HOUR, first + HOUR, first + 23 * HOUR):
            client.missing = ts
            with self.assertRaisesRegex(UserError, "成交和预热 K 线有缺口"):
                run_backtest(strategy(), settings, client, first + DAY)


class PerpetualAccountingTests(TestCase):
    def balance(self, report):
        cash = D(10000)
        for row in report["ledger"]:
            cash += D(row["amount"])
            self.assertEqual(cash, D(row["cash_after"]))
        metrics = report["metrics"]
        self.assertEqual(cash, D(metrics["cash_final"]))
        self.assertAlmostEqual(float(cash + D(metrics["unrealized_final"]) + D(metrics["equity_floor_adjustment"])),
                               metrics["final"])

    def test_partial_exit_and_no_future_volume_sizing(self):
        settings = dict(CONFIG, direction="long")
        rules = strategy(sell=comparison("gt", 0))
        rows = [candle(0, volume=500), candle(1, volume=100), candle(2, 110, 400), candle(3, 90, 99999)]
        report = swap(rows, settings, rules=rules)
        # Open 50 at 100, sell 10 at 110 and 40 at 90.
        self.assertEqual([f["quantity"] for f in report["fills"]], [50, 10, 40])
        self.assertEqual(report["metrics"]["partial"], 2)
        self.assertEqual(report["metrics"]["final"], 9700)
        self.balance(report)
        rows[1] = candle(1, volume=0)
        self.assertFalse(swap(rows[:2], settings)["fills"])

    def test_funding_uses_mark_at_settlement_before_later_liquidation(self):
        settings = dict(CONFIG, direction="long", leverage=10)
        rows = [candle(0, volume=10000), candle(4, volume=10000)]
        hourly = [candle(i) for i in range(8)]
        hourly[6], hourly[7] = candle(6, 120), candle(7, 50)
        report = swap(rows, settings, hourly, strategy(bar="4H", size_pct=100),
                      [(4 * HOUR, D(".001")), (6 * HOUR, D(".001")), (7 * HOUR, D(".001"))])
        funding = [row for row in report["ledger"] if row["type"] == "资金费"]
        self.assertEqual([(row["ts"], D(row["amount"])) for row in funding], [(6 * HOUR, D(-120))])
        self.assertEqual(report["metrics"]["liquidations"], 1)
        self.assertEqual(report["fills"][-1]["event_ts"], 7 * HOUR)
        self.balance(report)

    def test_inverse_short_receives_funding_in_base_currency(self):
        spec = dict(CONTRACT, ctType="inverse", ctVal="100", settleCcy="BTC")
        settings = dict(CONFIG, direction="short")
        rules = strategy(short_open=comparison("gt", 0), short_close=comparison("lt", 0))
        report = swap([candle(0, 100, 100), candle(1), candle(2, 200)], settings, rules=rules,
                      funding=[(2 * HOUR, D(".001"))], spec=spec)
        fee = next(row for row in report["ledger"] if row["type"] == "资金费")
        self.assertEqual(D(fee["notional"]), D(5))
        self.assertEqual(D(fee["amount"]), D(".005"))
        self.balance(report)

    def test_gap_liquidation_adjustments_and_intrabar_threshold(self):
        for mode, size, pnl, adjustment, final in (
                ("cross", 100, -30000, 20000, 0), ("isolated", 30, -9000, 6000, 7000)):
            with self.subTest(mode=mode):
                rows = [candle(0, volume=10000), candle(1, volume=10000), candle(2, 70)]
                report = swap(rows, dict(CONFIG, direction="long", margin_mode=mode, leverage=10),
                              rules=strategy(size_pct=size))
                exit, correction = report["ledger"][-2:]
                self.assertEqual((D(exit["pnl"]), D(correction["amount"])), (D(pnl), D(adjustment)))
                self.assertEqual(report["metrics"]["final"], final)
                self.balance(report)
        report = swap([candle(0, volume=10000), candle(1, low=70)], dict(CONFIG, direction="long", leverage=10),
                      rules=strategy(size_pct=100))
        self.assertEqual(report["fills"][-1]["price"], 90.9)
        self.assertEqual(report["metrics"]["final"], 900)
        self.balance(report)

    def test_e16_intrabar_drawdown_is_distinct_from_close_drawdown(self):
        report = swap([candle(0, volume=10000), candle(1, low=80, volume=10000)],
                      dict(CONFIG, direction="long", leverage=3), rules=strategy(size_pct=30))
        self.assertEqual(report["metrics"]["drawdown_pct"], 0)
        self.assertEqual(report["metrics"]["intrabar_drawdown_pct"], 18)
        self.assertEqual(report["metrics"]["position"], 90)

    def test_missing_hour_of_risk_marks_rejects_simulation(self):
        settings = dict(CONFIG, market="futures", catalog="SWAP", start="2025-04-01", end="2025-04-01",
                        direction="long")
        first = day_start(settings["start"], "开始日期")

        class MissingSwap:
            def historical_instrument(self, *args):
                return CONTRACT

            def position_tiers(self, *args):
                return [TIER]

            def funding_history(self, *args):
                return [(first + 8 * HOUR, D(".001"))], True

            def history(self, pair, bar, start, end, price="trade"):
                step = 4 * HOUR if bar == "4H" else HOUR
                return [candle(ts // HOUR) for ts in range(start, end, step)
                        if not (price == "mark" and bar == "1H" and ts == first + 8 * HOUR)]

        with self.assertRaisesRegex(UserError, "永续标记价格 K 线有缺口"):
            run_market_backtest(strategy(bar="4H"), settings, MissingSwap(), first + DAY)

    def test_daily_settlement_paginates_and_rejects_a_stalled_cursor(self):
        start = 20000 * 24 * HOUR
        timestamps = [start + day * 24 * HOUR for day in range(101)]
        spec = {"instId": "BTC-USDT-TEST", "instFamily": "BTC-USDT"}

        class SettlementMarket(OKX):
            def request(self, path, params):
                self.assert_path = path
                batch = [ts for ts in reversed(timestamps) if ts < params["after"]][:100]
                return [{"ts": str(ts), "details": [{"instId": spec["instId"], "settlePx": "10"}]} for ts in batch]

        market = SettlementMarket()
        result = market.daily_settlements(spec, start, timestamps[-1] + 1)
        self.assertEqual([ts for ts, _ in result], timestamps)
        self.assertEqual(market.assert_path, "/api/v5/public/settlement-history")

        class Stalled(SettlementMarket):
            def request(self, path, params):
                return [{"ts": str(params["after"]), "details": []}]

        with self.assertRaisesRegex(UserError, "分页未向前推进"):
            Stalled().daily_settlements(spec, start, timestamps[-1] + 1)

    def test_funding_coverage_checks_middle_and_trailing_gaps(self):
        market = OKX()
        pair = "BTC-USDT-SWAP"
        base = 480000 * HOUR
        for hours, expected in (([0, 4, 8, 12, 16], True), ([0, 4, 12, 16], False),
                                ([0, 4, 8], False), ([0], False)):
            with self.subTest(hours=hours):
                market.request = lambda _path, query: [
                    dict(instId=pair, fundingTime=str(base + n * HOUR), realizedRate=".001")
                    for n in reversed(hours) if base + n * HOUR < query["after"]
                ]
                events, covered = market.funding_history(pair, base + HOUR, base + 15 * HOUR)
                self.assertIs(covered, expected)
                if expected:
                    self.assertEqual([ts for ts, _rate in events], [base + n * HOUR for n in (4, 8, 12)])
