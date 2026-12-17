import copy
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
import json
import socket
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from okxbot.backtest import SimulatedIOC, run_backtest, simulate
from okxbot.okx import ApiError, Balance, Instrument, OKX, Ticker
from okxbot.store import Store
from okxbot.strategy import DAY, EXAMPLE, EXAMPLE_ID, HOUR, Candle, Signals, UserError, boundary, indicator
from okxbot.trader import HEARTBEAT_TIMEOUT, Trader
from okxbot.web import App, Handler

PAIR = "BTC-USDT"
CONFIG = {"max_order": "100", "max_position": "250", "daily_loss": "10"}
SAMPLE_CONFIG = {
    "start": "2025-04-01", "end": "2025-04-30", "initial": "10000",
    "fee_pct": "0.10", "slip_pct": "0.05", "source": "sample",
}


def rules_strategy():
    strategy = copy.deepcopy(EXAMPLE)
    strategy.update(name="离线现货验证", size_pct=100, stop_gain=0, stop_loss=0)
    for direction, op, threshold in (("buy", "gt", 1), ("sell", "lt", 200)):
        strategy[direction] = {"match": "all", "rules": [{
            "left": {"kind": "close"}, "op": op, "right": {"kind": "constant", "value": threshold},
        }]}
    return strategy


class Clock:
    value = boundary(1_780_330_800_000, DAY) + 10 * HOUR + 5_000

    def __call__(self):
        return self.value

    def advance(self, delta=HOUR):
        self.value += delta


class Vault(dict):
    def load(self, mode):
        return self.get(mode)

    def save(self, mode, value):
        self[mode] = dict(value)


class Market:
    def __init__(self, clock):
        self.clock = clock
        self.price = D("100")

    def history(self, pair, bar, first, end):
        price = float(self.price)
        return [Candle(ts, price, price, price, price) for ts in range(first, end, HOUR)]

    def recent(self, pair, bar, limit):
        ts = boundary(self.clock(), DAY)
        return [(Candle(ts, 100, 101, 98, 100), False)]

    def ticker(self, pair):
        return Ticker(self.clock(), self.price - 1, self.price, self.price)

    def price_limits(self, pair):
        return D("150"), D("50")

    def server_time(self):
        return self.clock()


class Broker:
    def __init__(self, clock):
        self.clock = clock
        self.log = []
        self.placed = []
        self.orders = {}
        self.matched = {}
        self.visibility = True
        self.expire = False
        self.drop_submission = False
        self.open_only = False
        self.cancelled = []
        self.base = D(25)
        self.include_manual = False

    def account(self):
        self.log.append("account")
        return "5012"

    def balances(self):
        self.log.append("balances")
        return {"USDT": Balance(D(20000), D(20000), D(1)), "BTC": Balance(self.base, self.base)}

    def instrument(self, pair):
        self.log.append("instrument")
        return Instrument("BTC", "USDT", D("0.1"), D("0.001"), D("0.01"), D(1000), D(100000), "USDT")

    def pending(self, pair):
        self.log.append("pending")
        orders = [order for order in self.orders.values() if order["state"] == "live"] if self.visibility else []
        if self.include_manual:
            orders.append({"ordId": "99", "instId": pair, "clOrdId": "manual"})
        return orders

    def recent_fills(self, pair):
        self.log.append("recent_fills")
        return list(self.matched.values()) if self.visibility else []

    def order_history(self, pair, start, end, archive=False):
        self.log.append("order_history")
        return [order for order in self.orders.values() if order["state"] in ("filled", "canceled")]

    def fills_between(self, pair, start, end):
        self.log.append("fills_between")
        return [row for row in self.matched.values() if start <= int(row["fillTime"]) <= end]

    def order(self, pair, client_id):
        self.log.append("order")
        return self.orders.get(client_id) if self.visibility else None

    def fills(self, pair, remote_id):
        self.log.append("fills")
        return [self.matched[remote_id]] if remote_id in self.matched else []

    def place(self, payload, expires_at=None):
        self.log.append("place")
        self.placed.append(payload)
        if self.drop_submission:
            raise ApiError("50004")
        order_id = payload["clOrdId"]
        remote = str(len(self.placed))
        state, quantity = ("live", "0") if self.open_only else ("filled", payload["sz"])
        self.orders[order_id] = {
            "ordId": remote, "clOrdId": order_id, "instId": payload["instId"], "side": payload["side"],
            "accFillSz": quantity, "state": state,
        }
        if not self.open_only:
            self.matched[remote] = {
                **self.orders[order_id], "billId": remote, "fillTime": str(self.clock()),
                "fillSz": quantity, "fillPx": payload["px"], "fee": "-0.001", "feeCcy": "USDT",
            }
        if self.expire:
            raise ApiError("50004")
        return remote

    def cancel(self, pair, client_id):
        self.log.append("cancel")
        self.cancelled.append(client_id)
        self.orders[client_id]["state"] = "canceled"


class StrategyAndBacktestTests(unittest.TestCase):
    def test_next_open_fee_slippage_and_no_fills_outside_interval(self):
        strategy = rules_strategy()
        start = 1_750_000_000_000
        candles = [Candle(start, 100, 100, 100, 100), Candle(start + HOUR, 120, 120, 115, 115),
                   Candle(start + 2 * HOUR, 87, 100, 87, 99)]
        result = simulate(strategy, candles, start, start + 3 * HOUR, 1000, .002, .01)
        buy, sell = result["fills"]
        self.assertEqual(buy["ts"], candles[1].ts)
        self.assertEqual(buy["signal_ts"], candles[0].ts + HOUR)
        self.assertAlmostEqual(buy["price"], 121.2)
        self.assertAlmostEqual(sell["price"], 86.13)
        self.assertAlmostEqual(buy["fee"], buy["price"] * buy["quantity"] * .002)
        self.assertAlmostEqual(result["metrics"]["final"], sell["price"] * sell["quantity"] * .998)
        self.assertGreater(result["metrics"]["drawdown_pct"], 0)
        self.assertEqual(result["metrics"]["trades"], 2)
        self.assertEqual(result["metrics"]["position"], 0)

    def test_ioc_caps_quantity_records_partial_fills_and_retries_exits(self):
        strategy = rules_strategy()
        start = 1_750_000_000_000
        candles = [Candle(start + i * HOUR, 100, close, 100, close) for i, close in enumerate((100, 100, 220, 220))]
        model = SimulatedIOC(Broker(Clock()).instrument(PAIR), D("0.5"), D(100), D(100), D(1000))
        result = simulate(strategy, candles, start, start + len(candles) * HOUR, 1000, 0, 0, model)
        self.assertEqual([fill["side"] for fill in result["fills"]], ["buy", "sell", "sell"])
        self.assertAlmostEqual(result["fills"][0]["quantity"], .499)
        self.assertAlmostEqual(result["fills"][1]["quantity"], .249)
        self.assertEqual(result["metrics"]["partial"], 3)
        self.assertEqual(len(result["exceptions"]), 3)
        self.assertGreater(result["metrics"]["position"], 0)

    def test_ioc_rejects_slippage_outside_limit_and_orders_below_minimum(self):
        instrument = Broker(Clock()).instrument(PAIR)
        model = SimulatedIOC(instrument, D(1), D(100), D(100), D(10))
        attempt = model.submit("buy", D(100), D(100), D(0), D("0.003"), D(0), D(1000), D(0))
        self.assertEqual(attempt.quantity, 0)
        self.assertIn("保护限价", attempt.reason)
        attempt = model.submit("buy", D(100), D(100), D(0), D(0), D(0), D(".1"), D(0))
        self.assertEqual(attempt.requested, 0)
        self.assertIn("最小下单量", attempt.reason)
        attempt = model.submit("buy", D(100), D(100), D(0), D(0), D(0), D(1000), D("-10"))
        self.assertIn("日内亏损上限", attempt.reason)

    def test_indicators_cross_and_boolean_combinations(self):
        series = [3, 2, 1, 2, 4]
        self.assertEqual(indicator("SMA", 2, series), [None, 2.5, 1.5, 1.5, 3])
        self.assertEqual(indicator("RSI", 2, [2, 2, 2]), [None, None, 50])
        self.assertEqual(indicator("RSI", 2, [1, 2, 3]), [None, None, 100])
        self.assertEqual(indicator("RSI", 2, [3, 2, 1]), [None, None, 0])
        self.assertAlmostEqual(indicator("EMA", 2, series)[-1], 59 / 18)
        candles = [Candle(i * HOUR, price, price, price, price) for i, price in enumerate(series)]
        strategy = rules_strategy()
        strategy["buy"]["rules"] = [
            {"left": {"kind": "close"}, "op": "cross_up", "right": {"kind": "constant", "value": 2}},
            {"left": {"kind": "RSI", "period": 2}, "op": "lt", "right": {"kind": "constant", "value": 30}},
        ]
        self.assertIsNone(Signals(strategy, candles).at(4))
        strategy["buy"]["match"] = "any"
        self.assertEqual(Signals(strategy, candles).at(4).rules, ["收盘价 上穿 2"])
        strategy["stop_loss"] = 3
        self.assertIn("止损", Signals(strategy, candles).at(3, 4).rules[0])

    def test_live_window_matches_replay_even_after_extended_flat_prices(self):
        strategy = rules_strategy()
        closes = list(range(100, 121)) + [120] * 80 + [119, 121, 125, 124]
        candles = [Candle(i * HOUR, p, p, p, p) for i, p in enumerate(closes)]
        for kind in ("RSI", "EMA", "SMA"):
            rule = strategy["buy"]["rules"][0]
            rule.update(left={"kind": kind, "period": 14}, op="cross_up",
                        right={"kind": "constant", "value": 70 if kind == "RSI" else 120})
            key = (kind, 14)
            replay = Signals(strategy, candles)
            for index in range(72, len(candles)):
                rolling = Signals(strategy, candles[index - 72:index + 1])
                self.assertEqual(replay.series[key][index], rolling.series[key][-1])
                self.assertEqual(replay.at(index), rolling.at(72))
        rule.update(left={"kind": "RSI", "period": 14}, op="gt", right={"kind": "constant", "value": 70})
        original = Signals(strategy, candles)
        rebuilt = Signals(strategy, candles[28:101])
        self.assertEqual(original.series[("RSI", 14)][100], 50)
        self.assertEqual(rebuilt.series[("RSI", 14)][-1], 50)
        self.assertEqual(original.at(100), rebuilt.at(72))
        self.assertIsNone(original.at(100))

    def test_sample_backtest_and_modified_version(self):
        with TemporaryDirectory() as directory:
            app = App(directory)
            draft = copy.deepcopy(EXAMPLE)
            draft["buy"]["rules"][0]["left"]["period"] = 18
            saved = app.store.save(draft, None, 1)
            revised = app.store.save(dict(draft, stop_loss=2), saved["id"], 2)
            self.assertEqual(revised["revision"], 2)
            self.assertEqual(app.store.version(saved["id"])["strategy"]["stop_loss"], 4)
            result = run_backtest(saved["strategy"], SAMPLE_CONFIG, None, 0)
            self.assertEqual(len(result["candles"]), 720)
            self.assertGreater(len(result["fills"]), 3)
            self.assertIn("EMA18 上穿 EMA60", result["fills"][0]["rules"])
            with self.assertRaises(UserError):
                app.store.save(EXAMPLE, EXAMPLE_ID, 3)


class FakeResponse:
    status = 200

    def __init__(self, rows):
        self.data = json.dumps({"code": "0", "data": rows}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, limit):
        return self.data[:limit]


class AdapterTests(unittest.TestCase):
    def test_demo_account_accepts_cash_trading_modes_without_changing_live_rule(self):
        details = {"uid": "1234", "perm": "read_only,trade", "acctLv": "2", "enableSpotBorrow": False}
        credentials = {"key": "fixture", "secret": "unused", "passphrase": "unused"}
        opener = SimpleNamespace(open=lambda *_args, **_kwargs: FakeResponse([details]))
        demo, live = OKX("demo", credentials, opener), OKX("live", credentials, opener)
        self.assertEqual(demo.account(), "1234")
        with self.assertRaisesRegex(UserError, "现货模式并关闭现货借币"):
            live.account()
        details.update(acctLv="3")
        with self.assertRaisesRegex(UserError, "进阶保证金模式"):
            demo.account()
        details.update(acctLv="1", enableSpotBorrow=True)
        with self.assertRaisesRegex(UserError, "借币当前已开启"):
            demo.account()
        details.update(enableSpotBorrow=False)
        self.assertEqual(demo.account(), "1234")
        self.assertEqual(live.account(), "1234")
        details.update(perm="read_only,trade,withdraw")
        with self.assertRaisesRegex(UserError, "提币权限"):
            demo.account()

    def test_demo_cash_sizing_cannot_use_collateral_or_send_margin_orders(self):
        credential = {"key": "fixture", "secret": "unused", "passphrase": "unused"}
        adapter = OKX("demo", credential)
        with patch.object(adapter, "request", return_value=[{"details": [
                {"ccy": "USDT", "availBal": "500", "cashBal": "25", "eqUsd": "500", "eq": "500"},
        ]}]) as request:
            self.assertEqual(adapter.balances()["USDT"].available, D(25))
            with self.assertRaisesRegex(UserError, "普通现货"):
                adapter.place({"instId": "BTC-USDT", "tdMode": "cross"})
            with self.assertRaisesRegex(UserError, "普通现货"):
                adapter.place({"instId": "BTC-USDT-SWAP", "tdMode": "cash"})
            self.assertEqual(request.call_count, 1)

    def test_request_uses_separate_headers_and_exact_hmac(self):
        import base64
        import hashlib
        import hmac

        requests = []

        def open_request(req, timeout):
            requests.append(req)
            return FakeResponse([{}])

        opener = SimpleNamespace(open=open_request)
        for mode in ("demo", "live"):
            key = {"key": mode + "-key", "secret": mode + "-secret", "passphrase": mode + "-pass"}
            adapter = OKX(mode, key, opener)
            expiry = 1_780_330_810_000
            adapter.request("/example", {"q": "space here"}, {"sz": "10"}, expires=True, expires_at=expiry)
            request = requests[-1]
            headers = {name.lower(): value for name, value in request.header_items()}
            signed = headers["ok-access-timestamp"].encode() + b"POST/example?q=space+here" + request.data
            expected = base64.b64encode(hmac.new(key["secret"].encode(), signed, hashlib.sha256).digest()).decode()
            self.assertEqual(headers["ok-access-sign"], expected)
            self.assertEqual(headers["ok-access-key"], key["key"])
            self.assertEqual(headers.get("x-simulated-trading"), "1" if mode == "demo" else None)
            self.assertEqual(headers["exptime"], str(expiry))

    def test_public_history_sorts_pages_ignores_open_candle_and_sends_no_secrets(self):
        calls = []
        epochs = [1_750_000_000_000 + k * HOUR for k in range(3)]

        def record(ts, flag):
            return [str(ts), "100", "105", "98", "104", "20", "0", "0", flag]

        def open_request(req, timeout):
            calls.append(req)
            rows = [record(epochs[2], "0"), record(epochs[1], "1")] if len(calls) == 1 else [record(epochs[0], "1")]
            return FakeResponse(rows)

        result = OKX(opener=SimpleNamespace(open=open_request)).history(PAIR, "1H", epochs[0], epochs[-1] + HOUR)
        self.assertEqual([row.ts for row in result], epochs[:2])
        self.assertIn(f"after={epochs[1]}", calls[1].full_url)
        self.assertFalse(any(name.startswith("ok-access") for name, _ in calls[0].header_items()))


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = Clock()
        self.store = Store(f"{self.temp.name}/db")
        self.vault = Vault()
        self.market = Market(self.clock)
        self.brokers = {mode: Broker(self.clock) for mode in ("demo", "live")}
        self.keys = []

        def broker_for(mode, credentials):
            self.keys.append((mode, credentials["key"]))
            return self.brokers[mode]

        self.make_trader = lambda: Trader(self.store, self.vault, self.market, broker_for, self.clock)
        self.trader = self.make_trader()
        self.version = self.store.save(rules_strategy(), None, self.clock())
        self.config = {"version": self.version["id"], **CONFIG}
        for mode in self.brokers:
            self.trader.test_connection(mode, {"key": f"{mode}-key", "secret": "secret", "passphrase": "pass"})

    def test_live_confirm_is_bound_to_version_limits_and_expires(self):
        with self.assertRaisesRegex(UserError, "确认启动实盘"):
            self.trader.start("live", self.config)
        review = self.trader.prepare_live(self.config)
        self.assertNotIn("uid", review)
        self.assertEqual(review["pair"], PAIR)
        self.assertEqual(review["limits"], CONFIG)
        self.assertEqual(self.store.runner("live")["status"], "idle")
        with self.assertRaisesRegex(UserError, "确认启动实盘"):
            self.trader.start("live", dict(self.config, max_order="200", token=review["token"]))
        self.clock.advance(121_000)
        with self.assertRaisesRegex(UserError, "确认启动实盘"):
            self.trader.start("live", dict(self.config, token=review["token"]))
        review = self.trader.prepare_live(self.config)
        result = self.trader.start("live", dict(self.config, token=review["token"]))
        self.assertEqual(result["status"], "checking")
        self.assertEqual(self.brokers["live"].placed, [])
        with self.assertRaisesRegex(UserError, "确认启动实盘"):
            self.trader.start("live", dict(self.config, token=review["token"]))

    def test_modes_credentials_intents_and_fills_are_isolated(self):
        with self.assertRaisesRegex(UserError, "各自创建"):
            self.trader.test_connection("demo", self.vault["live"])
        self.trader.start("demo", self.config)
        self.clock.advance()
        demo = self.trader.tick("demo")
        self.assertEqual(len(demo["fills"]), 1)
        self.assertEqual(self.trader.tick("live")["status"], "idle")
        self.assertEqual(self.brokers["live"].placed, [])
        self.assertEqual(self.trader.status("live")["orders"], [])
        self.assertIn(("demo", "demo-key"), self.keys)
        self.assertNotIn(("demo", "live-key"), self.keys)
        self.assertNotIn("passphrase", json.dumps(demo))

    def test_timeout_blocks_new_orders_then_restart_reconciles(self):
        self.trader.start("demo", self.config)
        exchange = self.brokers["demo"]
        exchange.expire, exchange.visibility = True, False
        self.clock.advance()
        unknown = self.trader.tick("demo")
        self.assertEqual(unknown["status"], "blocked")
        self.assertIn("暂未查到", unknown["message"])
        self.assertEqual(unknown["orders"][0]["state"], "unknown")
        self.assertEqual(exchange.log[-2:], ["place", "order"])
        self.clock.advance()
        self.trader.tick("demo")
        self.assertEqual(len(exchange.placed), 1)
        exchange.expire, exchange.visibility = False, True
        self.trader = self.make_trader()
        self.assertEqual(self.trader.status("demo")["status"], "checking")
        exchange.log.clear()
        result = self.trader.tick("demo", reconcile_only=True)
        self.assertEqual(exchange.log, ["account", "pending", "recent_fills", "order", "fills", "balances", "instrument"])
        self.assertEqual(len(result["fills"]), 1)
        self.assertEqual(result["orders"][0]["state"], "filled")
        self.assertEqual(result["position"]["qty"], exchange.placed[0]["sz"])
        self.trader.tick("demo", reconcile_only=True)
        self.assertEqual(len(self.trader.status("demo")["fills"]), 1)

    def test_recovery_checks_exchange_time_and_fills_before_ending_wait(self):
        exchange = self.brokers["demo"]
        exchange.drop_submission = True
        self.trader.start("demo", self.config)
        self.clock.advance()
        blocked = self.trader.tick("demo")
        order_id = blocked["orders"][0]["id"]
        with self.assertRaisesRegex(UserError, "1 分钟"):
            self.trader.recover_order("demo", order_id)
        self.clock.advance(75_000)
        exchange.matched["1"] = {"clOrdId": order_id, "fillTime": str(self.clock())}
        exchange.visibility = False
        with self.assertRaisesRegex(UserError, "成交记录"):
            self.trader.recover_order("demo", order_id)
        self.assertEqual(self.trader.status("demo")["orders"][0]["state"], "unknown")
        exchange.matched.clear()
        recovered = self.trader.recover_order("demo", order_id)["status"]
        self.assertEqual(recovered["status"], "stopped")
        self.assertEqual(recovered["orders"][0]["state"], "no_record")
        self.assertTrue(recovered["orders"][0]["settled"])
        self.clock.advance()
        self.assertEqual(self.make_trader().tick("demo")["status"], "stopped")
        self.assertEqual(len(exchange.placed), 1)

    def test_recover_canceled_ioc_reconciles_partial_fill_from_order_history(self):
        exchange = self.brokers["demo"]
        exchange.expire, exchange.visibility = True, False
        self.trader.start("demo", self.config)
        self.clock.advance()
        blocked = self.trader.tick("demo")
        order_id = blocked["orders"][0]["id"]
        exchange.orders[order_id].update(state="canceled", accFillSz="0.125")
        exchange.matched["1"]["fillSz"] = "0.125"
        self.clock.advance(75_000)
        result = self.make_trader().recover_order("demo", order_id)["status"]
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["orders"][0]["state"], "canceled")
        self.assertEqual(result["position"]["qty"], "0.125")
        self.assertEqual(len(result["fills"]), 1)

    def test_legacy_order_without_deadline_waits_after_restart(self):
        exchange = self.brokers["demo"]
        exchange.drop_submission = True
        self.trader.start("demo", self.config)
        self.clock.advance()
        order_id = self.trader.tick("demo")["orders"][0]["id"]
        order = self.store.find_order("demo", order_id, "")
        payload = json.loads(order["payload"])
        del payload["expires_at"]
        with self.store.db(immediate=True) as db:
            db.execute("UPDATE bot_order SET payload=? WHERE id=?", (json.dumps(payload), order_id))
        self.clock.advance()
        restarted = self.make_trader()
        with self.assertRaisesRegex(UserError, "1 分钟"):
            restarted.recover_order("demo", order_id)
        self.clock.advance(75_000)
        result = restarted.recover_order("demo", order_id)["status"]
        self.assertEqual(result["orders"][0]["state"], "no_record")

    def test_stop_is_persistent_and_blocks_sell_signals(self):
        exchange = self.brokers["demo"]
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        self.assertEqual(self.trader.stop("demo")["status"], "stopped")
        self.clock.advance()
        restarted = self.make_trader()
        self.assertEqual(restarted.tick("demo")["status"], "stopped")
        self.assertEqual(len(exchange.placed), 1)
        restarted.start("demo", self.config)
        self.clock.advance()
        self.assertEqual(restarted.tick("demo")["last_signal"]["side"], "sell")
        self.assertEqual(len(exchange.placed), 2)

    def test_same_bar_cannot_be_retried_even_after_cursor_rewinds(self):
        self.trader.start("demo", self.config)
        exchange = self.brokers["demo"]
        exchange.open_only = True
        self.clock.advance()
        self.trader.tick("demo")
        self.trader.cancel("demo")
        state = self.store.runner("demo")
        state["cursor"] -= HOUR
        self.store.update_runner(state)
        self.trader.tick("demo")
        self.assertEqual(len(exchange.placed), 1)
        self.assertIn("同一根 K 线", self.trader.status("demo")["last_signal"]["note"])

    def test_pending_live_review_cannot_restart_after_pause_stop_or_key_change(self):
        token = self.trader.prepare_live(self.config)["token"]
        self.trader.start("live", dict(self.config, token=token))
        for suspend in (self.trader.pause, self.trader.stop):
            old = self.trader.prepare_live(self.config)["token"]
            suspend("live")
            with self.assertRaisesRegex(UserError, "确认启动实盘"):
                self.trader.start("live", dict(self.config, token=old))
        old = self.trader.prepare_live(self.config)["token"]
        self.trader.test_connection("live", dict(self.vault["live"], key="replacement"))
        with self.assertRaisesRegex(UserError, "确认启动实盘"):
            self.trader.start("live", dict(self.config, token=old))

    def test_live_restart_reconciles_without_order_until_new_review(self):
        token = self.trader.prepare_live(self.config)["token"]
        self.trader.start("live", dict(self.config, token=token))
        self.clock.advance()
        restarted = self.make_trader()
        self.assertEqual(restarted.tick("live")["status"], "stopped")
        self.assertEqual(self.brokers["live"].placed, [])
        token = restarted.prepare_live(self.config)["token"]
        restarted.start("live", dict(self.config, token=token))
        restarted.tick("live")
        self.assertEqual([order["side"] for order in self.brokers["live"].placed], ["buy"])

    def test_recovery_uses_missed_sell_signal_and_current_quote(self):
        strategy = rules_strategy()
        strategy["sell"]["rules"][0]["right"]["value"] = 95
        version = self.store.save(strategy, None, self.clock())
        self.trader.start("demo", dict(self.config, version=version["id"]))
        self.clock.advance()
        self.trader.tick("demo")
        missed = boundary(self.clock(), HOUR)
        self.market.history = lambda pair, bar, start, end: [
            Candle(ts, *([90 if ts == missed else 100] * 4)) for ts in range(start, end, HOUR)
        ]
        self.clock.advance(2 * HOUR)
        result = self.make_trader().tick("demo")
        self.assertEqual([order["side"] for order in self.brokers["demo"].placed], ["buy", "sell"])
        self.assertEqual(result["last_signal"]["ts"], missed + HOUR)
        self.assertIn("当前报价", result["last_signal"]["note"])
        self.assertEqual(D(self.brokers["demo"].placed[-1]["px"]), D("98.8"))

    def test_recovery_never_sends_a_missed_entry(self):
        self.trader.start("demo", self.config)
        self.clock.advance(HOUR + 61_000)
        result = self.trader.tick("demo")
        self.assertIn("已超过收盘后 60 秒", result["last_signal"]["note"])
        self.assertEqual(self.brokers["demo"].placed, [])

    def test_missing_candle_with_position_does_not_advance_cursor(self):
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        cursor = self.store.runner("demo")["cursor"]
        market_history = self.market.history
        self.market.history = lambda *args: [c for c in market_history(*args) if c.ts != cursor + HOUR]
        self.clock.advance(2 * HOUR)
        result = self.trader.tick("demo")
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["cursor"], cursor)
        self.assertEqual(len(self.brokers["demo"].placed), 1)

    def test_switching_period_keeps_legal_exit_when_candle_start_is_shared(self):
        self.clock.value = boundary(self.clock(), DAY) + 8 * HOUR + 5000
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        revised = self.store.save(dict(rules_strategy(), bar="4H"), self.version["id"], self.clock())
        self.trader.start("demo", dict(self.config, version=revised["id"]))
        self.market.history = lambda pair, bar, start, end: [
            Candle(ts, 100, 100, 100, 100) for ts in range(start, end, 4 * HOUR)
        ]
        self.clock.advance(3 * HOUR)
        self.trader.tick("demo")
        orders = self.brokers["demo"].placed
        self.assertEqual([order["side"] for order in orders], ["buy", "sell"])
        buy = self.store.find_order("demo", orders[0]["clOrdId"], "")
        sell = self.store.find_order("demo", orders[1]["clOrdId"], "")
        self.assertEqual(buy["candle"], sell["candle"])
        self.assertEqual((buy["bar"], sell["bar"]), ("1H", "4H"))

    def test_version_change_does_not_discard_unchecked_exits(self):
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        revised = self.store.save(dict(rules_strategy(), bar="4H"), self.version["id"], self.clock())
        self.clock.advance()
        with self.assertRaisesRegex(UserError, "未检查的持仓退出信号"):
            self.trader.start("demo", dict(self.config, version=revised["id"]))
        self.assertEqual(self.store.runner("demo")["version"], self.version["id"])

    def test_same_side_and_close_do_not_duplicate_across_different_periods(self):
        modern = dict(self.trader.start("demo", self.config))
        start = boundary(self.clock(), 4 * HOUR)
        later = start + 4 * HOUR
        self.assertTrue(self.store.intent(modern, "period-1h", later - HOUR, "buy", {}, [], later))
        alternate = dict(modern, bar="4H")
        self.assertFalse(self.store.intent(alternate, "period-4h", start, "buy", {}, [], later))
        self.assertEqual(len(self.store.unsettled("demo", PAIR)), 1)

    def test_stop_blocks_send_during_validation_and_intent_write(self):
        for field in ("price_limits", "intent"):
            with self.subTest(field=field):
                self.trader.start("demo", self.config)
                self.clock.advance()
                target = self.market if field == "price_limits" else self.store
                original = getattr(target, field)
                entered, resume, stop_check = Event(), Event(), Event()
                runner = self.store.runner

                def block(*args, **kwargs):
                    result = original(*args, **kwargs)
                    entered.set()
                    if not resume.wait(3):
                        raise RuntimeError("test synchronization timed out")
                    return result

                def record_suspend(mode):
                    if self.trader.submission_suspended(mode):
                        stop_check.set()
                    return runner(mode)

                with patch.object(target, field, side_effect=block), patch.object(self.store, "runner", side_effect=record_suspend):
                    with ThreadPoolExecutor(2) as executor:
                        tick = executor.submit(self.trader.tick, "demo")
                        try:
                            self.assertTrue(entered.wait(2))
                            stop = executor.submit(self.trader.stop, "demo")
                            # A status read does not need the lock held by the active tick.
                            for _ in range(100):
                                if self.trader.status("demo")["status"] == "stopping":
                                    break
                                stop_check.wait(.01)
                            self.assertTrue(stop_check.is_set())
                            requested = self.clock()
                            self.clock.advance(7)
                        finally:
                            resume.set()
                        tick.result(timeout=3)
                        stopped = stop.result(timeout=3)
                        self.assertTrue(stopped["stopped"])
                        self.assertEqual((stopped["stop_requested_at"], stopped["stop_effective_at"]),
                                         (requested, requested + 7))
                self.assertEqual(self.brokers["demo"].placed, [])
                self.assertEqual(self.store.unsettled("demo", PAIR), [])

    def test_worker_storage_failure_is_visible_and_live_requires_review(self):
        token = self.trader.prepare_live(self.config)["token"]
        self.trader.start("live", dict(self.config, token=token))
        self.trader.tick("live")
        now = self.trader.heartbeat["live"]
        with patch("okxbot.trader.time.monotonic", return_value=now + HEARTBEAT_TIMEOUT + 1):
            self.assertEqual(self.trader.status("live")["status"], "offline")

        def end_poll(_seconds):
            self.trader.stop_event.set()

        with patch.object(self.store, "update_runner", side_effect=OSError("test storage failure")), \
                patch.object(self.trader.stop_event, "wait", side_effect=end_poll), self.assertLogs(level="ERROR"):
            self.trader.loop("live")
        self.trader.stop_event.clear()
        self.assertEqual(self.trader.status("live")["status"], "offline")
        self.clock.advance()
        self.assertEqual(self.trader.tick("live")["status"], "stopped")
        self.assertEqual(self.brokers["live"].placed, [])

    def test_pause_allows_strategy_exit_and_caps_orders(self):
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        self.trader.pause("demo")
        self.clock.advance()
        result = self.trader.tick("demo")
        self.assertEqual(result["last_signal"]["side"], "sell")
        self.assertTrue(result["paused"])
        orders = self.brokers["demo"].placed
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0]["tdMode"], "cash")
        self.assertEqual(orders[0]["stpMode"], "cancel_taker")
        self.assertLessEqual(D(orders[0]["px"]) * D(orders[0]["sz"]), D(CONFIG["max_order"]))
        self.assertLessEqual(D(orders[1]["sz"]), D(orders[0]["sz"]))
        self.clock.advance()
        result = self.trader.tick("demo")
        self.assertIn("已暂停开仓", result["last_signal"]["note"])
        self.assertEqual(len(orders), 2)

    def test_cancel_targets_only_owned_existing_orders(self):
        self.trader.start("demo", self.config)
        exchange = self.brokers["demo"]
        exchange.open_only = exchange.include_manual = True
        self.clock.advance()
        self.trader.tick("demo")
        response = self.trader.cancel("demo")
        self.assertEqual(response["requested"], 1)
        self.assertEqual(exchange.cancelled, [exchange.placed[0]["clOrdId"]])
        self.assertEqual(response["status"]["orders"][0]["state"], "canceled")

    def test_day_loss_stops_reopening_after_a_loss(self):
        self.config["daily_loss"] = "2"
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        self.market.price = D(90)
        self.clock.advance()
        self.trader.tick("demo")
        self.clock.advance()
        result = self.trader.tick("demo")
        self.assertIn("达到日内亏损上限", result["last_signal"]["note"])
        self.assertEqual(len(self.brokers["demo"].placed), 2)

    def test_cash_shortfall_pauses_new_orders_and_preserves_last_known_state(self):
        self.trader.start("demo", self.config)
        self.clock.advance()
        self.trader.tick("demo")
        self.brokers["demo"].base = D(0)
        self.clock.advance()
        result = self.trader.tick("demo")
        self.assertEqual(result["status"], "blocked")
        self.assertIn("余额低于机器人台账", result["message"])
        self.assertEqual(len(self.brokers["demo"].placed), 1)

    def test_saving_a_draft_keeps_active_version(self):
        self.trader.start("demo", self.config)
        updated = self.store.save(dict(rules_strategy(), size_pct=64), self.version["id"], self.clock())
        self.assertEqual(self.trader.status("demo")["version"], self.version["id"])
        self.trader.tick("demo", reconcile_only=True)
        self.assertEqual(self.trader.start("demo", dict(self.config, version=updated["id"]))["version"], updated["id"])


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = App(self.temp.name)

    def send_http(self, method, path, data=None, host="127.0.0.1:8765", origin="http://127.0.0.1:8765"):
        client, server = socket.socketpair()
        body = json.dumps(data).encode() if data is not None else b""
        headers = [
            f"{method} {path} HTTP/1.0", f"Host: {host}", f"Origin: {origin}",
            "X-Workbench-Request: 1", "Content-Type: application/json", f"Content-Length: {len(body)}",
        ]
        client.sendall(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
        Handler(server, ("127.0.0.1", 12345), SimpleNamespace(app=self.app, server_port=8765))
        server.close()
        with client:
            return client.makefile("rb").read()

    def test_http_loopback_origin_and_rendered_assets(self):
        document = self.send_http("GET", "/")
        self.assertIn(b"200 OK", document)
        self.assertIn(b"Content-Security-Policy:", document)
        self.assertIn(b'lang="zh-CN"', document)
        self.assertIn(b"403 Forbidden", self.send_http("GET", "/", host="outside.example"))
        self.assertIn(b"403 Forbidden", self.send_http("POST", "/api/backtest", SAMPLE_CONFIG, origin="http://outside.example"))

    def test_http_save_run_and_trade_selection_payloads(self):
        draft = copy.deepcopy(EXAMPLE)
        draft["buy"]["rules"][0]["left"]["period"] = 18
        response = self.send_http("POST", "/api/versions", {"strategy": draft})
        self.assertIn(b"201 Created", response)
        saved = json.loads(response.split(b"\r\n\r\n", 1)[1])
        # The larger backtest response uses the same application router.
        status, _, raw = self.app.response("POST", "/api/backtest", {**SAMPLE_CONFIG, "version": saved["id"]})
        result = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(result["version"]["id"], saved["id"])
        self.assertEqual(result["fills"][0]["rules"], ["EMA18 上穿 EMA60"])
        response = self.send_http("GET", "/api/trade/demo")
        self.assertIn(b'"configured":false', response)

    def test_saved_backtest_can_be_read_after_restarting(self):
        config = {**SAMPLE_CONFIG, "version": EXAMPLE_ID, "model": "ioc", "fill_pct": "60"}
        status, _, raw = self.app.response("POST", "/api/backtest", config)
        self.assertEqual(status, 200)
        result = json.loads(raw)
        self.assertGreater(result["metrics"]["partial"], 0)
        restarted = App(self.temp.name)
        status, _, raw = restarted.response("GET", "/api/backtests")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)[0]["id"], result["id"])
        status, _, raw = restarted.response("GET", f"/api/backtests/{result['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw), result)


if __name__ == "__main__":
    unittest.main()
