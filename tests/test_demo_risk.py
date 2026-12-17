"""Acceptance tests against an isolated broker for the spot demo runner."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal as D
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from okxbot.backtest import SimulatedIOC
from okxbot.okx import ApiError, Balance, Instrument
from okxbot.store import Book
from okxbot.strategy import Candle, DAY, HOUR, UserError, boundary
from okxbot.web import App
from test_workbench import Broker, Clock, Market, Vault, CONFIG, rules_strategy


class DemoRiskTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = Clock()
        self.market = Market(self.clock)
        self.broker = Broker(self.clock)
        self.vault = Vault()
        self.modes = []

        def broker(mode, credentials):
            self.modes.append(mode)
            if mode != "demo":
                raise AssertionError("risk acceptance accessed live")
            return self.broker

        self.make_app = lambda: App(self.temp.name, self.market, self.vault, broker, self.clock)
        self.app = self.make_app()
        self.app.trader.test_connection("demo", {"key": "fixture", "secret": "unused", "passphrase": "unused"})
        version = self.app.store.save(rules_strategy(), None, self.clock())
        self.config = dict(CONFIG, version=version["id"])
        self.app.trader.start("demo", self.config)

    def advance(self, app=None, delta=HOUR):
        self.clock.advance(delta)
        return (app or self.app).trader.tick("demo")

    def test_signal_order_remote_fill_and_position_reconcile_one_by_one(self):
        state = self.advance()
        self.assertAlmostEqual(D(state["position"]["qty"]), D(".998"))
        state = self.advance()
        self.assertEqual(D(state["position"]["qty"]), D(0))
        _, audit = self.app.api("GET", "/api/trade/demo/audit", {})
        self.assertEqual(len(audit["signals"]), 2)
        self.assertEqual([(row["side"], row["local_qty"], row["exchange_qty"], row["matched"])
                          for row in reversed(audit["orders"])],
                         [("buy", "0.998", "0.998", True), ("sell", "0.998", "0.998", True)])
        self.assertEqual([(row["bill"], D(row["position_after"])) for row in reversed(audit["fills"])],
                         [("1", D(".998")), ("2", D(0))])
        self.assertEqual(D(audit["position_check"]["robot_qty"]), D(0))
        for order in audit["orders"]:
            signal = next(row for row in audit["signals"] if row["ts"] == order["signal_ts"])
            self.assertEqual(signal["side"], order["side"])
            self.assertEqual(signal["bar"], order["bar"])
            self.assertTrue(order["remote_id"])

    def test_response_lost_after_fill_recovers_without_second_submission(self):
        original = self.broker.place

        def accepted_before_network_loss(*args, **kwargs):
            original(*args, **kwargs)
            self.broker.visibility = False
            raise ApiError("network")

        with patch.object(self.broker, "place", side_effect=accepted_before_network_loss):
            state = self.advance()
            self.assertEqual(state["orders"][0]["state"], "unknown")
            self.assertEqual(len(self.broker.placed), 1)
            self.advance()
        self.broker.visibility = True
        restarted = self.make_app()
        first = restarted.trader.tick("demo", reconcile_only=True)
        restarted.trader.tick("demo", reconcile_only=True)
        self.assertEqual(len(self.broker.placed), 1)
        self.assertEqual(len(first["fills"]), 1)
        audit = restarted.trader.demo_audit()
        self.assertEqual(audit["fills"][0]["position_after"], "0.998")
        self.assertTrue(audit["orders"][0]["matched"])
        self.assertIn("recovered", {event["kind"] for event in audit["events"]})

    def test_partial_receipt_flags_missing_fill_then_rebuilds_net_position(self):
        self.broker.open_only = True
        self.advance()
        order = self.broker.orders[self.broker.placed[0]["clOrdId"]]
        order.update(state="canceled", accFillSz=".25")
        rows = [{**order, "billId": bill, "fillTime": str(self.clock()), "fillSz": quantity,
                 "fillPx": "100.2", "fee": fee, "feeCcy": "BTC"}
                for bill, quantity, fee in (("1", ".1", "-.0001"), ("2", ".15", "-.00015"))]
        with patch.object(self.broker, "fills", return_value=rows[:1]):
            partial = self.app.trader.tick("demo", reconcile_only=True)
        self.assertEqual(partial["status"], "blocked")
        record = self.app.trader.demo_audit()["orders"][0]
        self.assertFalse(record["matched"])
        self.assertEqual((D(record["local_qty"]), D(record["exchange_qty"])), (D(".1"), D(".25")))
        with patch.object(self.broker, "fills", return_value=rows):
            self.app.trader.tick("demo", reconcile_only=True)
            self.app.trader.tick("demo", reconcile_only=True)
        audit = self.app.trader.demo_audit()
        self.assertTrue(audit["orders"][0]["matched"])
        self.assertEqual([D(row["position_after"]) for row in reversed(audit["fills"])],
                         [D(".0999"), D(".24975")])
        self.assertEqual(D(audit["position_check"]["robot_qty"]), D(".24975"))
        self.assertEqual(len(self.broker.placed), 1)

    def test_cancel_partially_filled_order_even_if_fills_arrive_after_cancel(self):
        self.broker.open_only = True
        self.advance()
        client_id = self.broker.placed[0]["clOrdId"]
        remote = self.broker.orders[client_id]
        remote.update(state="partially_filled", accFillSz=".25")
        fill = {**remote, "billId": "1", "fillTime": str(self.clock()), "fillSz": ".25",
                "fillPx": "100.2", "fee": "-.00025", "feeCcy": "BTC"}
        self.app.trader.demo_risk.stop()
        with patch.object(self.broker, "fills", return_value=[]):
            status, response = self.app.api("POST", "/api/trade/demo/cancel", {})
        self.assertEqual((status, response["requested"]), (200, 1))
        self.assertEqual(self.broker.cancelled, [client_id])
        self.assertFalse(response["status"]["orders"][0]["settled"])
        with patch.object(self.broker, "fills", return_value=[fill]):
            current = self.app.trader.tick("demo", reconcile_only=True)
        self.assertEqual(current["orders"][0]["state"], "canceled")
        self.assertTrue(current["orders"][0]["settled"])
        self.assertEqual(D(current["position"]["qty"]), D(".24975"))

    def test_disconnection_alert_deduplicates_and_recovers_missed_exit(self):
        rules = rules_strategy()
        rules["sell"]["rules"][0]["right"]["value"] = 95
        config = dict(self.config, version=self.app.store.save(rules, None, self.clock())["id"])
        self.app.trader.start("demo", config)
        self.advance()
        missed = boundary(self.clock(), HOUR)

        def history(pair, bar, first, end):
            rows = []
            for ts in range(first, end, HOUR):
                p = 90 if ts == missed else 100
                rows.append(Candle(ts, p, p, p, p, 100))
            return rows

        self.market.history = history
        with patch.object(self.broker, "pending", side_effect=ApiError("network")):
            self.advance()
            self.app.trader.tick("demo")
        recovered = self.advance()
        self.assertEqual([row["side"] for row in self.broker.placed], ["buy", "sell"])
        self.assertEqual(recovered["last_signal"]["ts"], missed + HOUR)
        self.assertGreater(self.clock(), missed + HOUR)
        events = self.app.trader.demo_audit()["events"]
        self.assertEqual(sum(row["kind"] == "network" for row in events), 1)
        self.assertEqual(sum(row["kind"] == "recovered" for row in events), 1)

    def test_e13_replay_and_runner_enforce_the_same_usd_order_limit(self):
        runner = self.app.trader
        state = self.app.store.runner("demo")
        balances = self.broker.balances()
        ticker = self.market.ticker("BTC-USDT")
        for limit, expected in ((20, D(".199")), (1, D(0))):
            instrument = Instrument("BTC", "USDT", D(".1"), D(".001"), D(".01"),
                                    D(1000), D(limit), "USDT")
            replay = SimulatedIOC(instrument, D(1), D(100), D(250), D(10))
            estimate = replay.submit("buy", ticker.ask, D(100), D(0), D(0), D(0),
                                     balances["USDT"].available, D(0), quote_usd=D(1))
            order = runner.order_payload(state, rules_strategy(), instrument, balances, Book(), ticker, "buy")
            self.assertEqual(estimate.requested, expected)
            self.assertEqual(D(order["sz"]) if order else D(0), expected)
            if not expected:
                self.assertIn("低于最小", estimate.reason)

    def test_e15_retries_exact_remainder_after_restart_without_repeating_intent(self):
        self.assertEqual(D(self.advance()["position"]["qty"]), D(".998"))
        self.market.price = D(150)
        first_exit = self.advance()
        self.assertEqual(D(first_exit["position"]["qty"]), D(".327"))
        self.advance(delta=9999)
        self.assertEqual(len(self.broker.placed), 2)
        restarted = self.make_app()
        self.assertEqual(D(self.advance(restarted, delta=1)["position"]["qty"]), D(0))
        restarted.trader.tick("demo")
        self.assertEqual([D(row["sz"]) for row in self.broker.placed], [D(".998"), D(".671"), D(".327")])
        orders = [row for row in restarted.trader.status("demo")["orders"] if row["side"] == "sell"]
        self.assertEqual(len({row["id"] for row in orders}), 2)
        self.assertEqual(len({row["candle_close"] for row in orders}), 1)

    def test_exit_retry_waits_for_fills_and_quiet_after_either_stop(self):
        self.advance()
        self.market.price = D(150)
        self.broker.open_only = True
        self.advance()
        order = self.broker.orders[self.broker.placed[-1]["clOrdId"]]
        order.update(state="canceled", accFillSz=".2")
        self.assertEqual(self.advance(delta=10000)["status"], "blocked")
        self.assertEqual(len(self.broker.placed), 2)
        self.broker.matched[order["ordId"]] = {
            **order, "billId": "2", "fillTime": str(self.clock()), "fillSz": ".2",
            "fillPx": "149", "fee": "-.01", "feeCcy": "USDT",
        }
        self.advance(delta=10000)
        self.app.trader.stop("demo")
        self.assertTrue(self.advance(delta=10000)["stopped"])
        self.app.trader.emergency_stop_demo()
        self.assertTrue(self.advance(delta=10000)["emergency"]["active"])
        self.assertEqual(len(self.broker.placed), 2)

    def test_exit_retry_limit_is_persistent_after_rejection_and_rollover(self):
        self.advance()
        self.market.price = D(150)
        calls = []

        def reject(payload, **_):
            calls.append(payload)
            raise ApiError("51008")

        with patch.object(self.broker, "place", side_effect=reject):
            self.advance()
            for _ in range(3):
                self.advance(delta=10000)
            result = self.advance(self.make_app(), delta=HOUR)
        self.assertEqual(len(calls), 4)
        self.assertEqual(len({payload["clOrdId"] for payload in calls}), 4)
        self.assertIn("重试上限", result["message"])
        self.assertEqual(D(result["position"]["qty"]), D(".998"))

    def test_partial_ioc_and_buy_fee_determine_retry_quantity_after_restart(self):
        place = self.broker.place

        def place_with_partial_exit(payload, **kwargs):
            if payload["side"] == "buy":
                remote = place(payload, **kwargs)
                self.broker.matched[remote].update(fee="-.002", feeCcy="BTC")
                return remote
            if len(self.broker.placed) != 1:
                return place(payload, **kwargs)
            self.broker.open_only = True
            try:
                remote = place(payload, **kwargs)
            finally:
                self.broker.open_only = False
            order = self.broker.orders[payload["clOrdId"]]
            order.update(state="canceled", accFillSz=".500")
            self.broker.matched[remote] = {
                **order, "billId": "2", "fillTime": str(self.clock()), "fillSz": ".500",
                "fillPx": payload["px"], "fee": "-.01", "feeCcy": "USDT",
            }
            return remote

        with patch.object(self.broker, "place", side_effect=place_with_partial_exit):
            self.assertEqual(D(self.advance()["position"]["qty"]), D(".996"))
            self.market.price = D(150)
            self.assertEqual(D(self.advance()["position"]["qty"]), D(".496"))
            self.assertEqual(len(self.broker.placed), 2)
            restarted = self.make_app()
            self.advance(restarted, delta=9999)
            self.assertEqual(len(self.broker.placed), 2)
            self.assertEqual(D(self.advance(restarted, delta=1)["position"]["qty"]), D(0))
            restarted.trader.tick("demo")
        self.assertEqual([D(order["sz"]) for order in self.broker.placed], [D(".998"), D(".671"), D(".496")])
        audit = restarted.trader.demo_audit()
        self.assertTrue(all(row["matched"] for row in audit["orders"]))
        self.assertEqual([(row["fee_ccy"], D(row["fee"])) for row in reversed(audit["fills"])],
                         [("BTC", D("-.002")), ("USDT", D("-.01")), ("USDT", D("-.001"))])

    def test_rolled_back_exit_registration_keeps_the_previous_attempt(self):
        self.advance()
        self.market.price = D(150)
        self.advance()
        store = self.app.store
        previous = store.runner("demo")["exit_retry"]
        save_runner = store.save_runner
        fail_once = True

        def save(db, state):
            nonlocal fail_once
            if fail_once and state.get("exit_retry", {}).get("attempt") == 1:
                fail_once = False
                raise OSError("failed before the order transaction committed")
            save_runner(db, state)

        with patch.object(store, "save_runner", side_effect=save), self.assertLogs(level="ERROR"):
            self.assertEqual(self.advance(delta=10000)["status"], "blocked")
        self.assertEqual(store.runner("demo")["exit_retry"], previous)
        self.assertEqual(len(self.broker.placed), 2)
        self.assertEqual(store.unsettled("demo"), [])
        restored = self.advance(self.make_app(), delta=1)
        self.assertEqual(len(self.broker.placed), 3)
        self.assertEqual(D(restored["position"]["qty"]), D(0))

    def test_emergency_returns_during_slow_network_and_survives_restart(self):
        entered, resume = Event(), Event()
        price_limits = self.market.price_limits

        def blocked(*args):
            entered.set()
            if not resume.wait(3):
                raise RuntimeError("test failed to release validation")
            return price_limits(*args)

        with patch.object(self.market, "price_limits", side_effect=blocked), ThreadPoolExecutor(2) as pool:
            running = pool.submit(self.advance)
            try:
                self.assertTrue(entered.wait(2))
                stop = pool.submit(self.app.api, "POST", "/api/trade/demo/emergency", {})
                self.assertTrue(stop.result(timeout=1)[1]["active"])
                self.assertFalse(running.done())
            finally:
                resume.set()
            running.result(timeout=2)
        self.assertEqual(self.broker.placed, [])
        restarted = self.make_app()
        self.assertTrue(restarted.trader.status("demo")["emergency"]["active"])
        with self.assertRaisesRegex(UserError, "紧急停止"):
            restarted.trader.start("demo", self.config)
        self.advance(restarted)
        status, result = restarted.api("POST", "/api/trade/demo/clear-emergency", {})
        self.assertEqual(status, 200)
        self.assertFalse(result["emergency"]["active"])
        self.assertTrue(result["stopped"])
        self.advance(restarted)
        self.assertEqual(self.broker.placed, [])
        restarted.trader.start("demo", self.config)
        self.advance(restarted)
        self.assertEqual(len(self.broker.placed), 1)

    def test_emergency_while_order_in_flight_keeps_gate_until_terminal(self):
        entered, resume = Event(), Event()
        self.broker.open_only = True
        original = self.broker.place

        def delayed(*args, **kwargs):
            remote = original(*args, **kwargs)
            entered.set()
            if not resume.wait(3):
                raise RuntimeError("test failed to release receipt")
            return remote

        with patch.object(self.broker, "place", side_effect=delayed), ThreadPoolExecutor(2) as pool:
            running = pool.submit(self.advance)
            try:
                self.assertTrue(entered.wait(2))
                self.assertTrue(self.app.api("POST", "/api/trade/demo/emergency", {})[1]["active"])
            finally:
                resume.set()
            running.result(timeout=2)
        with self.assertRaisesRegex(UserError, "在途委托"):
            self.app.trader.clear_demo_emergency()
        stopped = self.app.trader.tick("demo")
        self.assertTrue(stopped["emergency"]["report"]["complete"])
        self.assertEqual(stopped["orders"][0]["state"], "canceled")
        self.app.trader.clear_demo_emergency()
        self.advance()
        self.assertEqual(len(self.broker.placed), 1)
        self.assertEqual(len(self.broker.cancelled), 1)

    def test_emergency_retries_on_restart_and_preserves_partial_position_and_foreign_order(self):
        self.broker.open_only = True
        self.advance()
        client_id = self.broker.placed[0]["clOrdId"]
        remote = self.broker.orders[client_id]
        remote.update(state="partially_filled", accFillSz=".25")
        fill = {**remote, "billId": "1", "fillTime": str(self.clock()), "fillSz": ".25",
                "fillPx": "100.2", "fee": "-.00025", "feeCcy": "BTC"}
        self.broker.orders["manual"] = dict(remote, clOrdId="manual", ordId="867", state="live")
        self.app.api("POST", "/api/trade/demo/emergency", {})
        with patch.object(self.broker, "cancel", side_effect=ApiError("network")):
            failed = self.app.trader.tick("demo")
        self.assertTrue(failed["stopped"])
        self.assertFalse(failed["emergency"]["report"]["complete"])
        restarted = self.make_app()
        with patch.object(self.broker, "fills", return_value=[fill]):
            stopped = restarted.trader.tick("demo")
        self.assertTrue(stopped["emergency"]["report"]["complete"])
        self.assertEqual(stopped["emergency"]["report"]["positions"],
                         [{"pair": "BTC-USDT", "base": "BTC", "qty": "0.24975"}])
        self.assertEqual(self.broker.cancelled, [client_id])
        self.assertEqual(self.broker.orders["manual"]["state"], "live")
        self.assertEqual(len(self.broker.placed), 1)

    def test_emergency_between_intent_and_send_records_no_submission(self):
        intent = self.app.store.intent

        def halt_after_intent(*args, **kwargs):
            added = intent(*args, **kwargs)
            self.app.trader.demo_risk.stop()
            return added

        with patch.object(self.app.store, "intent", side_effect=halt_after_intent):
            stopped = self.advance()
        self.assertTrue(stopped["emergency"]["active"])
        self.assertEqual(stopped["orders"][0]["state"], "not_sent")
        self.assertTrue(stopped["orders"][0]["settled"])
        self.assertEqual(self.broker.placed, [])

    def test_risk_loss_carries_across_same_quote_and_resets_next_day(self):
        self.app.trader.start("demo", dict(self.config, daily_loss="2"))
        self.advance()
        self.market.price = D(90)
        self.advance()
        self.advance()
        revised = self.app.store.save(dict(rules_strategy(), pair="ETH-USDT"), None, self.clock())
        self.broker.instrument = lambda _: Instrument("ETH", "USDT", D(".1"), D(".001"), D(".01"),
                                                      D(1000), D(100000), "USDT")
        self.broker.balances = lambda: {"USDT": Balance(D(20000), D(20000), D(1)),
                                        "ETH": Balance(D(10), D(10))}
        self.broker.recent_fills = lambda pair: [row for row in self.broker.matched.values() if row["instId"] == pair]
        self.app.trader.start("demo", dict(self.config, version=revised["id"], daily_loss="100"))
        checked = self.advance()
        self.assertTrue(checked["account_risk"]["latched"])
        self.assertEqual(len(self.broker.placed), 2)
        self.advance(delta=DAY)
        self.assertEqual(self.broker.placed[-1]["instId"], "ETH-USDT")

    def test_independent_check_rejects_out_of_limit_payload_and_live_routes_absent(self):
        payload = {"instId": "BTC-USDT", "side": "buy", "px": "100", "sz": "2"}
        with patch.object(self.app.trader, "order_payload", return_value=payload):
            self.assertIn("模拟风控", self.advance()["last_signal"]["note"])
        self.assertEqual(self.broker.placed, [])
        self.assertEqual(self.app.api("POST", "/api/trade/live/emergency", {})[0], 404)
        self.assertEqual(set(self.modes), {"demo"})
