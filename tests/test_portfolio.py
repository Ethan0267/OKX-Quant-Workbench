from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from okxbot.portfolio import (
    Repository,
    UserError,
    audit,
    create,
    fill,
    register,
    terminal,
)
from okxbot.store import Store
from okxbot.strategy import EXAMPLE_ID


class PortfolioTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "test.sqlite")
        self.repo = Repository(self.store)
        self.book = create(
            self.store, {"total": 10000, "parts": [{"version": EXAMPLE_ID, "weight": w} for w in (60, 40)]}
        )

    def test_ownership(self):
        b = self.book
        for k, q in enumerate((".05", ".02")):
            oid = register(b, str(k), 1, "buy", q, 60000)
            fill(b, oid, str(k), q, 60000)
            terminal(b, oid, q)
        self.assertEqual(audit(b, {"BTC-USDT": 60000})[0], 5800)
        with self.assertRaises(UserError):
            register(b, "0", 2, "sell", ".07", 66000)
        oid = register(b, "0", 2, "sell", ".05", 66000)
        fill(b, oid, "sale", ".05", 66000)
        terminal(b, oid, ".05")
        self.assertEqual(audit(b, {"BTC-USDT": 66000})[:2], (9100, 10420))
        self.assertEqual(D(b["members"]["1"]["qty"]), D(".02"))

    def test_fee_duplicate_delay_and_rollback(self):
        b = self.book
        oid = register(b, "0", 1, "buy", 8, 1)
        for _ in range(2):
            fill(b, oid, "a", 4, 1, ".004", True)
        with self.assertRaises(UserError):
            terminal(b, oid, 8)
        self.assertEqual(b["orders"][oid]["hold"], "4")
        fill(b, oid, "b", 4, 1, ".004", True)
        terminal(b, oid, 8)
        oid = register(b, "0", 2, "sell", 7, 1)
        fill(b, oid, "c", 7, 1, ".007")
        terminal(b, oid, 7)
        self.assertEqual(D(b["members"]["0"]["qty"]), D(".992"))
        self.assertEqual(D(b["members"]["0"]["cash"]), D("5998.993"))
        uid = self.repo.add(b)

        def fail(book):
            register(book, "1", 1, "buy", 1, 1)
            raise OSError

        with self.assertRaises(IOError):
            self.repo.change(uid, fail)
        self.assertEqual(Repository(self.store).change(uid, lambda x: x), b)

    def test_concurrent(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from okxbot.portfolio import frozen, reserve_order

        b = self.book
        b["exposure"] = "1000"
        for m in b["members"].values():
            m["status"] = "运行"
        uid = self.repo.add(b)
        gate = Barrier(2)

        def attempt(k):
            gate.wait()
            try:
                return reserve_order(self.repo, uid, k, 1, "buy", 7, 100, 0, {"BTC-USDT": 100}, 1)
            except UserError:
                return None

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sum(map(bool, pool.map(attempt, ["0", "1"]))), 1)
        after = self.repo.change(uid, lambda x: x)
        self.assertEqual(1000 - sum(frozen(after, k, "buy") for k in after["members"]), 300)

    def test_limits_and_isolation(self):
        from okxbot.portfolio import approve, risk

        b = self.book
        a, c = b["members"].values()
        a.update(status="运行", loss="10")
        c.update(status="运行")
        c["strategy"]["pair"] = "ETH-USDT"
        b.update(blocked=["ETH-USDT"], pair_limit="500", loss="20")
        marks = {"BTC-USDT": 100, "ETH-USDT": 100}

        def buy(k, q):
            return approve(b, k, 1, "buy", q, 100, 0, marks, 1)

        with self.assertRaises(UserError):
            buy("1", 1)
        with self.assertRaises(UserError):
            buy("0", 6)
        oid = buy("0", 4)
        fill(b, oid, "a", 4, 100)
        terminal(b, oid, 4)
        marks["BTC-USDT"] = 97
        risk(b, marks, 2)
        self.assertTrue(a["locked"] and not b["locked"])
        marks["BTC-USDT"] = 95
        risk(b, marks, 3)
        marks["BTC-USDT"] = 100
        risk(b, marks, 4)
        self.assertTrue(b["locked"])
        risk(b, marks, 86400000)
        self.assertFalse(b["locked"])
        b.update(blocked=[], fault=True)
        with self.assertRaises(UserError):
            buy("1", 1)

    def sample(self):
        from okxbot.portfolio_replay import capture

        return capture(
            self.book,
            {"source": "sample", "start": "2025-04-01", "end": "2025-04-12", "fee": ".1", "slip": ".05"},
            None,
            0,
        )

    def test_replay(self):
        import json

        from okxbot.portfolio_replay import Replay, validate_windows

        snap = self.sample()
        b = Replay(snap).run()
        self.assertTrue(b["bills"])
        self.assertEqual(b, Replay(json.loads(json.dumps(snap))).run())
        windows = validate_windows(b["curve"])
        self.assertEqual(len(windows), 3)
        for d in snap["data"].values():
            d["rows"][-1][4] *= 2
        revised = Replay(snap).run()
        self.assertEqual(b["orders"], revised["orders"])
        self.assertEqual(windows[0], validate_windows(revised["curve"])[0])

    def test_capacity_and_gap(self):
        from okxbot.portfolio_replay import Replay, capture

        snap = self.sample()
        for data in snap["data"].values():
            for row in data["rows"]:
                row[5] = 0.01
        b = Replay(snap).run()
        self.assertEqual(sum(D(o["filled"]) for o in list(b["orders"].values())[:2]), D(".001"))

        class Market:
            def history(self, *args):
                return []

            def instrument(self, *args):
                return None

        with self.assertRaisesRegex(UserError, "缺口"):
            capture(
                self.book, {"source": "okx", "start": "2025-04-01", "end": "2025-04-02"}, Market(), 10**14
            )

    def test_mixed(self):
        from okxbot.backtest import SAMPLE_INSTRUMENT
        from okxbot.portfolio_replay import Replay, capture, compare
        from okxbot.strategy import BARS, Candle

        class Market:
            def history(self, pair, bar, start, end):
                return [
                    Candle(t, 100, 105, 95, 100 + i % 5, 10)
                    for i, t in enumerate(range(start, end, BARS[bar][0]))
                ]

            def instrument(self, pair):
                return SAMPLE_INSTRUMENT

        self.book["members"]["1"]["strategy"].update(pair="ETH-USDT", bar="15m")
        snap = capture(
            self.book, {"source": "okx", "start": "2025-04-01", "end": "2025-04-02"}, Market(), 10**14
        )
        book = Replay(snap).run()
        self.assertEqual(len(book["curve"]), 193)
        self.assertEqual(set(compare(snap)), {"0", "1"})

    def test_virtual_recovery(self):
        from okxbot.portfolio_runner import VirtualRunner, control

        class Exchange:
            virtual = True

            def __init__(self):
                self.sent = []

            remote = None

            def submit(self, o):
                self.sent.append(o)
                raise OSError

            def query(self, c):
                return self.remote

        for emergency in (False, True):
            b = self.book
            for k, q in enumerate((7, 5)):
                m = b["members"][str(k)]
                m["strategy"]["pair"] = "XTZ-USDT"
                if not D(m["qty"]):
                    oid = register(b, str(k), 1, "buy", q, 1)
                    fill(b, oid, str(k), q, 1)
                    terminal(b, oid, q)
            control(b, "*", "运行")
            uid = self.repo.add(b)
            ex = Exchange()
            runner = VirtualRunner(self.repo, uid, ex)
            marks = {"XTZ-USDT": 1}
            runner.send("0", 2, "sell", 7, 1, marks, 100)
            runner.reconcile(110)
            with self.assertRaises(UserError):
                runner.send("0", 2, "sell", 7, 1, marks, 120)
            ex.remote = dict(ex.sent[-1], done=True, actual=4, fills=[])
            runner.reconcile(130)
            with self.assertRaises(UserError):
                runner.send("0", 3, "sell", 3, 1, marks, 20000)
            ex.remote["fills"] = [{"qty": 4, "price": 1, "bill": "partial"}]
            runner.reconcile(21000)
            runner = VirtualRunner(Repository(self.store), uid, ex)
            with self.assertRaises(UserError):
                runner.send("0", 3, "sell", 7, 1, marks, 30999)
            if emergency:
                self.repo.change(uid, lambda x: control(x, "*", "急停"))
                with self.assertRaises(UserError):
                    runner.send("0", 3, "sell", 3, 1, marks, 32000)
            else:
                runner.send("0", 3, "sell", 7, 1, marks, 32000)
                self.assertEqual(D(ex.sent[-1]["qty"]), 3)
                ex.remote = dict(
                    ex.sent[-1], done=True, actual=3, fills=[{"qty": 3, "price": 1, "bill": "last"}]
                )
                runner.reconcile(33000)
                runner.reconcile(34000)
            members = self.repo.change(uid, lambda x: x["members"])
            self.assertEqual(D(members["1"]["qty"]), 5)
            self.assertEqual(D(members["0"]["qty"]), 3 if emergency else 0)
            self.assertEqual(len(ex.sent), 1 if emergency else 2)

    def test_paper_controls(self):
        from okxbot.portfolio_runner import advance, control

        snap = self.sample()
        b = self.book
        control(b, "*", "运行")
        control(b, "1", "暂停")
        advance(snap, b, 0, 100)
        advance(snap, b, 100, 100)
        self.assertEqual({o["owner"] for o in b["orders"].values()}, {"0"})
        with self.assertRaises(UserError):
            advance(snap, b, 0, 1)
        control(b, "*", "急停")
        with self.assertRaises(UserError):
            advance(snap, b, 100, 1)
        with self.assertRaises(UserError):
            control(b, "1", "运行")

    def test_attribution(self):
        from okxbot.portfolio_stats import metrics

        b = self.book
        b["curve"] = [
            {
                "ts": i * 86400000,
                "equity": str(a + c),
                "values": {"0": str(a), "1": str(c)},
                "invested": {"0": "0", "1": "0"},
            }
            for i, (a, c) in enumerate([(6000, 4000), (6900, 3900), (6600, 3800)])
        ]
        result = metrics(b)
        self.assertEqual((result["final"], result["net"]), ("10400", 4))
        self.assertEqual([x["pnl"] for x in result["parts"].values()], ["600", "-200"])
        self.assertEqual([x["decline"] for x in result["parts"].values()], ["-300", "-100"])
        self.assertIsNone(result["calmar"])
        self.assertIsNone(result["correlation"]["0/1"])

    def test_full_flow_and_model(self):
        from types import SimpleNamespace

        from okxbot.portfolio_api import portfolio_api

        app = SimpleNamespace(store=self.store, clock=lambda: 0, market=None, research=None)

        def call(op, **opts):
            return portfolio_api(app, dict(op=op, **opts))

        config = call("save", total=10000, parts=[{"version": EXAMPLE_ID, "weight": w} for w in (60, 40)])
        doc = call(
            "run",
            id=config["id"],
            source="sample",
            start="2025-04-01",
            end="2025-04-30",
            fee=".1",
            slip=".05",
        )
        uid = doc["id"]
        self.assertGreater(len(doc["book"]["orders"]), 4)
        self.assertLess(len(doc["book"]["events"]), 20)
        oid = next(iter(doc["book"]["orders"]))
        call("note", id=uid, order=oid, note="test")
        self.assertEqual(call("open", id=uid)["notes"][oid], "test")
        self.assertTrue(call("verify", id=uid)["verified"])

        def model(mode, context, messages):
            self.assertIn("filled", context["report_facts"])
            return {"action": "answer", "reply": "[filled] [net]"}

        app.research = SimpleNamespace(model_plan=model)
        answer = call("review", id=uid, provider="chatgpt", question="收益", order=oid)
        self.assertEqual(answer["references"][0]["value"], doc["book"]["orders"][oid]["filled"])
        app.research.model_plan = lambda *args: {"action": "answer", "reply": "盈利999 [net]"}
        with self.assertRaises(UserError):
            call("review", id=uid, provider="chatgpt", question="收益")
        alt = call("review", id=uid, exclude="0", question="去掉第一个策略")
        self.assertNotEqual(alt["references"][0]["value"], doc["stats"]["net"])
        paper = call("paper", id=uid)
        call("control", id=paper["id"], key="*", status="运行")
        stepped = call("step", id=paper["id"], cursor=0, steps=100)
        self.assertEqual(stepped["book"]["cursor"], 100)

    def test_rebuild_and_insufficient_wallet(self):
        from okxbot.portfolio import reconcile_assets
        from okxbot.portfolio_runner import VirtualRunner, control

        b = self.book
        control(b, "*", "运行")
        oid = register(b, "0", 1, "buy", 1, 100)
        fill(b, oid, "a", 1, 100)
        terminal(b, oid, 1)
        self.assertEqual(reconcile_assets(b, {"USDT": 12000, "BTC": 5}), {"USDT": 9900, "BTC": 1})
        uid = self.repo.add(b)

        class Exchange:
            virtual = True

            def balances(self):
                return {"USDT": 9900, "BTC": ".99"}

        runner = VirtualRunner(self.repo, uid, Exchange())
        with self.assertRaisesRegex(UserError, "余额"):
            runner.reconcile(30)
        with self.assertRaisesRegex(UserError, "停止"):
            runner.send("1", 1, "buy", 1, 100, {"BTC-USDT": 100}, 35)
        b["members"]["0"]["cash"] = "9999"
        with self.assertRaisesRegex(UserError, "账差"):
            reconcile_assets(b)

    def test_inflight_stop_and_identity(self):
        from okxbot.portfolio_runner import VirtualRunner, control

        class Exchange:
            virtual = True
            canceled = None

            def submit(self, o):
                self.remote = dict(o, done=False, actual=2, fills=[{"bill": "a", "qty": 2, "price": 100}])

            def query(self, c):
                return self.remote.copy()

            def cancel(self, c):
                self.canceled = c
                self.remote["done"] = True

        for foreign in (True, False):
            control(self.book, "*", "运行")
            uid = self.repo.add(self.book)
            ex = Exchange()
            runner = VirtualRunner(self.repo, uid, ex)
            runner.send("0", 1, "buy", 3, 100, {"BTC-USDT": 100}, 1)
            self.repo.change(uid, lambda b: control(b, "*", "急停"))
            if foreign:
                ex.remote["client"] = "foreign"
                with self.assertRaisesRegex(UserError, "归属"):
                    runner.reconcile(2)
                self.assertIsNone(ex.canceled)
            else:
                runner.reconcile(2)
                self.assertEqual(ex.canceled, ex.remote["client"])
                runner.reconcile(3)
                b = self.repo.change(uid, lambda x: x)
                self.assertEqual(D(b["members"]["0"]["qty"]), 2)
                self.assertEqual(b["orders"]["0/buy/1"]["state"], "撤余")
                self.assertTrue(b["emergency"])

    def test_paper_parity(self):
        import json

        from okxbot.portfolio_replay import Replay
        from okxbot.portfolio_runner import advance, control

        snap = self.sample()
        ref = Replay(snap).run()
        b = self.book
        control(b, "*", "运行")
        while not b.get("finished"):
            advance(snap, b, b.get("cursor", 0), 73)
            b = json.loads(json.dumps(b))
            self.assertEqual(len(b["curve"]), b["cursor"] + 1)
        for field in ("orders", "bills", "curve", "events"):
            self.assertEqual(b[field], ref[field])

    def test_exchange_evidence_fixture(self):
        from okxbot.portfolio_evidence import verify_session

        b = self.book
        for member in b["members"].values():
            member["strategy"]["pair"] = "XTZ-USDT"
        history = []
        fills = []
        for n, (k, side, req, actual) in enumerate(
            [("0", "buy", 7, 7), ("1", "buy", 5, 5), ("0", "sell", 7, 4), ("0", "sell", 3, 3)]
        ):
            oid = register(b, k, n, side, req, ".2")
            client = f"C{n}"
            b["orders"][oid].update(client=client, pair="XTZ-USDT")
            fill(b, oid, str(n), actual, ".2", ".001")
            terminal(b, oid, actual)
            common = {"clOrdId": client, "ordId": str(n), "side": side, "instId": "XTZ-USDT"}
            history.append(
                dict(
                    common,
                    sz=req,
                    accFillSz=actual,
                    tdMode="cash",
                    ordType="ioc",
                    px=".2",
                    state="filled" if req == actual else "canceled",
                )
            )
            fills.append(
                dict(common, billId=str(n), fillSz=actual, fillPx=".2", fee="-.001", feeCcy="USDT")
            )
        before = {"USDT": "10000", "XTZ": ".992"}
        after = {"USDT": "9998.996", "XTZ": "5.992"}
        self.assertEqual(verify_session(b, history, fills, before, after)["fills"], 4)
        for orders, rows, wallet in [
            (history + history[:1], fills, after),
            (history, fills[:-1], after),
            (history, fills, dict(after, XTZ="5")),
            (history, [dict(fills[0], fee="-.002"), *fills[1:]], after),
            (history, [dict(fills[0], ordId="1"), *fills[1:]], after),
        ]:
            with self.assertRaises(UserError):
                verify_session(b, orders, rows, before, wallet)

    def test_first_open_parity(self):
        def test_rules(label):
            """Explicit acceptance rules only, never represented as a user's investment strategy."""

            def group(op):
                return {
                    "match": "all",
                    "rules": [{"left": {"kind": "close"}, "op": op, "right": {"kind": "constant", "value": 0}}],
                }

            return {
                "name": "E32 验收信号 " + label,
                "pair": "XTZ-USDT",
                "bar": "1m",
                "size_pct": 100,
                "stop_gain": 0,
                "stop_loss": 0,
                "buy": group("gt"),
                "sell": group("gt" if label == "A" else "lt"),
            }
        from okxbot.portfolio_replay import Replay
        from okxbot.backtest import simulate
        from okxbot.strategy import Candle

        snap = self.sample()
        start = snap["start"]
        strategy = dict(test_rules("B"), pair="BTC-USDT", bar="1H")
        strategy["buy"]["rules"][0]["right"]["value"] = 1
        snap["config"]["members"]["0"]["strategy"] = strategy
        rows = [[start + i * 3600000, price, price, price, price, 1000]
                for i, price in enumerate([100, 100, 120, 120], -1)]
        snap["data"]["0"]["rows"] = rows
        snap.update(fee="0", slip="0")
        single = simulate(strategy, [Candle(*row) for row in rows], start, snap["end"], 6000, 0, 0)
        result = Replay(snap, ["0"]).run()
        order = next(iter(result["orders"].values()))
        self.assertEqual(order["ts"], single["fills"][0]["ts"])
        self.assertEqual(D(order["price"]), 120)
        self.assertEqual(D(result["curve"][-1]["equity"]), 10000)
        snap.update(fee=".001", slip=".0005")
        paid = Replay(snap, ["0"]).run()
        bill = next(iter(paid["bills"].values()))
        self.assertFalse(bill["base"])
        self.assertEqual(D(bill["price"]), D("120.06"))
        self.assertEqual(D(bill["fee"]), D(bill["qty"]) * D("0.12006"))
        from okxbot.backtest import SimulatedIOC, SAMPLE_INSTRUMENT
        snap["source"] = "okx"
        execution = SimulatedIOC(SAMPLE_INSTRUMENT, D(1), D(6000), D(6000), D(6000))
        live_like = simulate(strategy, [Candle(*row) for row in rows], start, snap["end"], 6000,
                             ".001", ".0005", execution=execution, use_limit=False, volume_model=True)
        actual = Replay(snap, ["0"]).run()
        bill = next(iter(actual["bills"].values()))
        self.assertTrue(bill["base"])
        for field, name in [("fee", "fee_exact"), ("qty", "quantity_exact"), ("price", "price_exact")]:
            self.assertEqual(D(bill[field]), D(live_like["fills"][0][name]))
        self.assertEqual(D(actual["members"]["0"]["qty"]), D(live_like["fills"][0]["quantity_after"]))
        snap.update(source="sample", fee="0", slip="0")
        snap.pop("execution_version")
        self.assertEqual(D(Replay(snap, ["0"]).run()["curve"][-1]["equity"]), 11200)

    def test_review_corruption(self):
        from okxbot.portfolio_api import review
        from okxbot.portfolio_replay import Replay, compare
        from unittest.mock import Mock
        snap = self.sample()
        book = Replay(snap).run()
        doc = dict(kind="回测", snap=snap, book=book, solo=compare(snap))
        last = book["curve"][-1]
        for obj, key in [(last, "equity"), (last["values"], "0")]:
            obj[key] = str(D(obj[key]) + 1000)
        research = Mock()
        with self.assertRaisesRegex(UserError, "复算"):
            review(research, doc, {"question": "收益", "id": "test"})
        research.model_plan.assert_not_called()

    def test_review_fee_before_model(self):
        from okxbot.portfolio_api import digest, review
        from okxbot.portfolio_replay import Replay, compare
        from unittest.mock import Mock
        snap = self.sample()
        book = Replay(snap).run()
        doc = dict(kind="回测", snap=snap, book=book, solo=compare(snap))
        doc["digest"] = digest(doc)
        next(iter(book["bills"].values()))["fee"] = "999"
        research = Mock()
        with self.assertRaisesRegex(UserError, "完整性"):
            review(research, doc, dict(id="test", question="收益", provider="chatgpt"))
        research.model_plan.assert_not_called()
