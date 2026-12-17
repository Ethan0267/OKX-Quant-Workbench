import unittest
from dataclasses import replace
from decimal import Decimal

from okxbot.market_backtest import Position, Product, replay
from okxbot.strategy import Candle, EXAMPLE, HOUR


CONFIG = {"initial": 10000, "margin_mode": "cross", "direction": "both", "leverage": 3,
          "fee_pct": 0, "slip_pct": 0}
TIER = {"maxSz": "10000", "minSz": "0", "maxLever": "20", "imr": "0.05", "mmr": "0.01"}
CONTRACT = {"ctType": "linear", "tickSz": "0.01", "lotSz": "1", "minSz": "1",
            "ctVal": "1", "ctMult": "1", "settleCcy": "USDT", "lever": "20"}


def comparison(op, right):
    return {"match": "all", "rules": [{"left": {"kind": "close"}, "op": op,
                                      "right": {"kind": "constant", "value": right}}]}


class MarketReplayTests(unittest.TestCase):
    def test_coin_option_premium_pnl_and_expiry_use_linear_premium_changes(self):
        spec = dict(CONTRACT, ctType="inverse", ctMult="0.01", settleCcy="BTC",
                    uly="BTC-USD", stk="48000", optType="C", tickSz="0.0001")
        product = Product(spec, "OPTION", "options", dict(CONFIG, direction="long"), [],
                          [(Decimal("0.005"), Decimal("0.0005"))])
        position = Position(Decimal("100"), 1, Decimal("0.05"), Decimal("0.05"), None)
        self.assertEqual(product.pnl(position, Decimal("0.02")), Decimal("-0.03"))
        self.assertEqual(product.delivery(Decimal("50000"))[0], Decimal("0.04"))
        self.assertEqual(product.execution_price(Decimal("0.0052"), "buy"), Decimal("0.0055"))

        strategy = dict(EXAMPLE, bar="1H", buy=comparison("gt", 0), sell=comparison("lt", 0))
        candles = [Candle(i * HOUR, .05, .05, .05, .05, 100) for i in range(3)]
        marks = {c.ts: c for c in candles}
        for volume in (20, 100, 900):
            rows = [candles[0], replace(candles[1], volume=volume), candles[2]]
            result = replay(strategy, rows, 0, 3 * HOUR, product, dict(CONFIG, initial=1, direction="long"),
                            marks, {}, [], delivery=(3 * HOUR, Decimal("50000")))
            self.assertEqual(result["fills"][0]["quantity"], 10)
            self.assertAlmostEqual(result["metrics"]["final"], .999)
            self.assertEqual(result["fills"][-1]["action"], "行权结算")
        old = replay(strategy, candles, 0, 3 * HOUR, product, dict(CONFIG, initial=1, direction="long"),
                     marks, {}, [], delivery=(3 * HOUR, Decimal("50000")), limit_option_volume=False)
        self.assertAlmostEqual(old["metrics"]["final"], .99)

    def test_hedge_can_hold_separate_long_and_short_positions(self):
        settings = dict(CONFIG, position_mode="hedge")
        product = Product(CONTRACT, "SWAP", "futures", settings, [TIER])
        strategy = dict(EXAMPLE, bar="1H", buy=comparison("gt", 0), sell=comparison("lt", 0),
                        short_open=comparison("gt", 0), short_close=comparison("lt", 0))
        candles = [Candle(i * HOUR, 100, 100, 100, 100) for i in range(3)]
        funding = [(2 * HOUR, Decimal("0.001"))]
        report = replay(strategy, candles, 0, 3 * HOUR, product, settings, {c.ts: c for c in candles}, {}, funding)
        self.assertEqual([fill["action"] for fill in report["fills"]], ["开多", "开空"])
        self.assertEqual(report["metrics"]["position_long"], 90)
        self.assertEqual(report["metrics"]["position_short"], 63)
        self.assertEqual(report["metrics"]["funding"], -2.7)

    def test_inverse_futures_pnl_uses_reciprocal_prices(self):
        product = Product(dict(CONTRACT, ctType="inverse", ctVal="100", settleCcy="BTC"),
                          "FUTURES", "futures", CONFIG, [TIER])
        position = Position(Decimal("1"), 1, Decimal("10000"), Decimal("0.01"), None)
        self.assertEqual(product.pnl(position, Decimal("20000")), Decimal("0.005"))
