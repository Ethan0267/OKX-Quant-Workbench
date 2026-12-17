"""Offline regression cases for backtest provenance and repeatability."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from okxbot.backtest import SAMPLE_INSTRUMENT, day_start, run_backtest
from okxbot.okx import ApiError
from okxbot.replay_bundle import capture_backtest, verify_backtest
from okxbot.strategy import BARS, Candle, HOUR, UserError
from okxbot.web import App
from test_backtest_accounting import strategy
from test_market_backtest import CONFIG, CONTRACT, TIER, comparison


DATE = "2025-04-01"
FIRST = day_start(DATE, "开始日期")
SPOT_END = FIRST + 3 * HOUR
SWAP_END = FIRST + 12 * HOUR
SPOT_SETTINGS = {
    "start": DATE, "end": DATE, "initial": 1000, "fee_pct": 1, "slip_pct": 0,
    "source": "okx", "model": "ioc",
}
SWAP_SETTINGS = dict(CONFIG, start=DATE, end=DATE, market="futures", catalog="SWAP",
                     direction="long", leverage=10)


def roundtrip(value):
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


class SpotMarket:
    def __init__(self, first_bar_volume=10, quote_usd=2):
        self.first_bar_volume = first_bar_volume
        self.quote_usd = quote_usd
        self.instrument_calls = []
        self.history_calls = []

    def history(self, pair, bar, start, end, price="trade"):
        self.history_calls.append((pair, bar, start, end, price))
        candles = []
        for ts in range(start, end, BARS[bar][0]):
            if price == "index":
                p, volume = self.quote_usd, None
            else:
                p = 110 if ts >= FIRST + 2 * HOUR else 100
                volume = self.first_bar_volume if ts == FIRST else 100
            candles.append(Candle(ts, p, p, p, p, volume))
        return candles

    def instrument(self, pair):
        self.instrument_calls.append(pair)
        return replace(SAMPLE_INSTRUMENT, max_usd=Decimal(300))


class SwapMarket:
    def __init__(self):
        self.history_calls = []

    def historical_instrument(self, kind, pair, family):
        return dict(CONTRACT)

    def position_tiers(self, kind, mode, spec):
        return [dict(TIER)]

    def history(self, pair, bar, start, end, price="trade"):
        self.history_calls.append((bar, price))
        candles = []
        for ts in range(start, end, BARS[bar][0]):
            p = 120 if price == "mark" and ts == FIRST + 6 * HOUR else 100
            candles.append(Candle(ts, p, p, p, p, 10000 if price == "trade" else None))
        return candles

    def funding_history(self, pair, start, end):
        return [(FIRST + 6 * HOUR, Decimal("0.001"))], True


class OfflineMarket:
    def __getattr__(self, name):
        raise AssertionError(f"offline verification tried to access market.{name}")


class BundleTests(TestCase):
    def test_spot_input_includes_warmup_volume_contract_and_quote_index(self):
        market = SpotMarket()
        rules = strategy(size_pct=100, sell=comparison("gt", 0))
        result, bundle, provenance = capture_backtest("spot", rules, SPOT_SETTINGS, market, SPOT_END)
        self.assertEqual(market.instrument_calls, ["BTC-USDT"])
        self.assertEqual(market.history_calls, [
            ("BTC-USDT", "1H", FIRST - 2 * HOUR, SPOT_END, "trade"),
            ("USDT-USD", "1H", FIRST, SPOT_END, "index"),
        ])
        self.assertEqual(Decimal(result["metrics"]["cash_final"]), Decimal("1007.811"))
        self.assertEqual([Decimal(fill["quantity_exact"]) for fill in result["fills"]],
                         [Decimal(1), Decimal("0.99")])
        self.assertEqual(provenance["schema_version"], 1)
        self.assertEqual(provenance["as_of"], SPOT_END)
        self.assertTrue(provenance["engine_version"])
        self.assertRegex(provenance["input_sha256"], r"^[a-f0-9]{64}$")
        self.assertRegex(provenance["result_sha256"], r"^[a-f0-9]{64}$")
        self.assertTrue(any(series["count"] == 5 for series in provenance["series"]))
        self.assertTrue(any(series["count"] == 3 for series in provenance["series"]))
        verified = verify_backtest(roundtrip(bundle), roundtrip(provenance))
        self.assertIs(verified["matched"], True)
        self.assertEqual(verified["actual_sha256"], provenance["result_sha256"])
        self.assertEqual(verified["expected_sha256"], provenance["result_sha256"])

    def test_input_hash_tracks_sources_and_settings(self):
        rules = strategy(size_pct=100, sell=comparison("gt", 0))
        first, _, original = capture_backtest("spot", rules, SPOT_SETTINGS, SpotMarket(), SPOT_END)
        same, _, identical = capture_backtest("spot", rules, SPOT_SETTINGS, SpotMarket(), SPOT_END)
        self.assertEqual(first, same)
        self.assertEqual(original["input_sha256"], identical["input_sha256"])
        for market, settings in (
            (SpotMarket(first_bar_volume=20), SPOT_SETTINGS),
            (SpotMarket(quote_usd=4), SPOT_SETTINGS),
            (SpotMarket(), dict(SPOT_SETTINGS, fee_pct=0)),
        ):
            with self.subTest(market=market.history_calls, settings=settings):
                result, _, changed = capture_backtest("spot", rules, settings, market, SPOT_END)
                self.assertNotEqual(first["metrics"]["cash_final"], result["metrics"]["cash_final"])
                self.assertNotEqual(original["input_sha256"], changed["input_sha256"])
                self.assertNotEqual(original["result_sha256"], changed["result_sha256"])

    def test_swap_preserves_subperiod_marks_and_funding(self):
        market = SwapMarket()
        rules = strategy(pair="BTC-USDT-SWAP", bar="4H", market="futures", size_pct=100,
                         sell=comparison("gt", 0))
        result, bundle, provenance = capture_backtest("market", rules, SWAP_SETTINGS, market, SWAP_END)
        self.assertIn(("4H", "trade"), market.history_calls)
        self.assertIn(("4H", "mark"), market.history_calls)
        self.assertIn(("1H", "mark"), market.history_calls)
        funding = [row for row in result["ledger"] if row["type"] == "资金费"]
        self.assertEqual([(row["ts"], Decimal(row["amount"])) for row in funding],
                         [(FIRST + 6 * HOUR, Decimal("-120"))])
        self.assertEqual(Decimal(result["metrics"]["cash_final"]), Decimal("9880"))
        self.assertTrue(verify_backtest(roundtrip(bundle), roundtrip(provenance))["matched"])

    def test_expired_future_replays_recorded_catalog_failure_and_fallback(self):
        expiry = FIRST + 3 * HOUR
        pair = "BTC-USDT-250401"

        class ExpiredFuture(SwapMarket):
            def historical_instrument(self, kind, instrument, family):
                raise ApiError("51001")

            def delivery_price(self, spec, timestamp):
                if timestamp != expiry:
                    raise AssertionError("incorrect delivery timestamp")
                return Decimal("110")

        snapshot_calls = []

        def snapshot(kind, family, instrument):
            snapshot_calls.append((kind, family, instrument))
            return dict(CONTRACT, expTime=str(expiry))

        rules = strategy(pair=pair, market="futures")
        settings = dict(SWAP_SETTINGS, catalog="FUTURES", leverage=3)
        result, bundle, provenance = capture_backtest("market", rules, settings, ExpiredFuture(),
                                                      expiry + HOUR, snapshot=snapshot)
        self.assertEqual(snapshot_calls, [("FUTURES", "", pair)])
        self.assertEqual(result["fills"][-1]["action"], "到期交割")
        self.assertTrue(verify_backtest(roundtrip(bundle), roundtrip(provenance))["matched"])
        self.assertEqual(len(snapshot_calls), 1)

    def test_rejects_missing_tradfi_session_and_unaligned_expiry(self):
        class GappedMarket(SwapMarket):
            def historical_instrument(self, kind, pair, family):
                return dict(CONTRACT, instCategory="4")

            def history(self, pair, bar, start, end, price="trade"):
                rows = super().history(pair, bar, start, end, price)
                return [row for row in rows if row.ts not in range(FIRST + HOUR, FIRST + 8 * HOUR, HOUR)]

        trade = strategy(pair="TEST-USDT-SWAP", market="tradfi")
        settings = dict(SWAP_SETTINGS, market="tradfi")
        with self.assertRaisesRegex(UserError, "无法确认是否休市"):
            capture_backtest("market", trade, settings, GappedMarket(), SWAP_END)

        class UnalignedExpiry(SwapMarket):
            def historical_instrument(self, kind, pair, family):
                return dict(CONTRACT, expTime=str(FIRST + 4 * HOUR))

        future = strategy(pair="TEST-USDT-EXPIRED", market="futures", bar="1D")
        settings = dict(SWAP_SETTINGS, catalog="FUTURES", start="2025-03-29")
        with self.assertRaisesRegex(UserError, "跨越到期时间"):
            capture_backtest("market", future, settings, UnalignedExpiry(), FIRST + 24 * HOUR)

    def test_daily_settlement_rejects_a_missing_event(self):
        class DailyFuture(SwapMarket):
            def historical_instrument(self, kind, pair, family):
                return dict(CONTRACT, futureSettlement=True)

            def daily_settlements(self, spec, start, end):
                return []

        rules = strategy(pair="TEST-USDT-FUTURE", market="futures")
        with self.assertRaisesRegex(UserError, "每日结算完整"):
            capture_backtest("market", rules, dict(SWAP_SETTINGS, catalog="FUTURES"),
                             DailyFuture(), FIRST + 24 * HOUR)

    def test_built_in_sample_is_recorded_and_replays_without_regenerating(self):
        rules = strategy(size_pct=100, sell=comparison("gt", 0))
        settings = dict(SPOT_SETTINGS, source="sample")
        _, bundle, provenance = capture_backtest("spot", rules, settings, OfflineMarket(), SPOT_END)
        self.assertTrue(any(series["count"] == 26 for series in provenance["series"]))
        blocked = AssertionError("generated sample instead of using frozen input")
        with patch("okxbot.backtest.sample_candles", side_effect=blocked), \
                patch("okxbot.replay_bundle.sample_candles", side_effect=blocked, create=True):
            self.assertTrue(verify_backtest(roundtrip(bundle), roundtrip(provenance))["matched"])

    def test_corrupt_bundle_rejected_and_changed_expected_result_reported(self):
        rules = strategy(size_pct=100, sell=comparison("gt", 0))
        _, bundle, provenance = capture_backtest("spot", rules, SPOT_SETTINGS, SpotMarket(), SPOT_END)
        corrupted = deepcopy(bundle)
        corrupted["as_of"] = SPOT_END + HOUR
        with self.assertRaises(UserError):
            verify_backtest(corrupted, provenance)
        mismatching = dict(provenance, result_sha256="0" * 64)
        verdict = verify_backtest(bundle, mismatching)
        self.assertIs(verdict["matched"], False)
        self.assertEqual(verdict["expected_sha256"], "0" * 64)
        self.assertEqual(verdict["actual_sha256"], provenance["result_sha256"])


class BundlePersistenceTests(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.app = App(self.temp.name, market=SpotMarket(), clock=lambda: SPOT_END)
        self.rules = strategy(size_pct=100, sell=comparison("gt", 0))
        self.version = self.app.store.save(self.rules, None, SPOT_END)

    def request(self, app, method, path, body=None):
        status, _, raw = app.response(method, path, body)
        return status, json.loads(raw)

    def test_restarted_app_reads_and_verifies_original_report_entirely_offline(self):
        status, report = self.request(self.app, "POST", "/api/backtest",
                                      dict(SPOT_SETTINGS, version=self.version["id"]))
        self.assertEqual(status, 200, report)
        self.assertEqual(report["version"]["id"], self.version["id"])
        self.assertNotIn("bundle", report)
        self.app.store.save(dict(self.rules, size_pct=20), self.version["id"], SPOT_END + 1)
        restarted = App(self.temp.name, market=OfflineMarket(), clock=lambda: SPOT_END + HOUR)
        path = f"/api/backtests/{report['id']}"
        self.assertEqual(self.request(restarted, "GET", path), (200, report))
        status, summaries = self.request(restarted, "GET", "/api/backtests")
        self.assertEqual(status, 200)
        self.assertEqual(summaries[0]["id"], report["id"])
        status, bundle = self.request(restarted, "GET", f"{path}/bundle")
        self.assertEqual(status, 200, bundle)
        self.assertEqual(bundle["as_of"], SPOT_END)
        with patch("okxbot.okx.OKX.request", side_effect=AssertionError("network used during verification")):
            status, verified = self.request(restarted, "POST", f"{path}/verify", {})
        self.assertEqual(status, 200, verified)
        self.assertTrue(verified["matched"])
        self.assertEqual(verified["actual_sha256"], report["provenance"]["result_sha256"])

    def test_legacy_report_remains_readable_without_fabricated_provenance(self):
        old = run_backtest(self.rules, SPOT_SETTINGS, SpotMarket(), SPOT_END)
        legacy = self.app.store.save_backtest(dict(old, version=self.version), SPOT_END)
        restarted = App(self.temp.name, market=OfflineMarket())
        path = f"/api/backtests/{legacy['id']}"
        status, report = self.request(restarted, "GET", path)
        self.assertEqual(status, 200, report)
        self.assertEqual(report["metrics"], legacy["metrics"])
        self.assertIsNone(report.get("provenance"))
        for method, suffix in (("GET", "bundle"), ("POST", "verify")):
            with self.subTest(action=suffix):
                status, error = self.request(restarted, method, f"{path}/{suffix}", {})
                self.assertEqual(status, 400, error)
                self.assertTrue(error["error"])

    def test_verification_rejects_modified_saved_results(self):
        report = self.app.run_report(self.version, SPOT_SETTINGS)
        report["metrics"]["final"] += 1
        with self.app.store.db(immediate=True) as db:
            db.execute("UPDATE backtest_report SET result=? WHERE id=?", (json.dumps(report), report["id"]))
        status, error = self.request(self.app, "POST", f"/api/backtests/{report['id']}/verify", {})
        self.assertEqual(status, 400, error)
        self.assertIn("校验失败", error["error"])

    def test_verification_rejects_report_linked_to_other_strategy_rules(self):
        report = self.app.run_report(self.version, SPOT_SETTINGS)
        report["version"]["strategy"]["size_pct"] = 17
        with self.app.store.db() as db:
            db.execute("UPDATE backtest_report SET result=? WHERE id=?", (json.dumps(report), report["id"]))
        status, error = self.request(self.app, "POST", f"/api/backtests/{report['id']}/verify", {})
        self.assertEqual(status, 400, error)
        self.assertIn("策略规则", error["error"])

    def test_research_version_and_report_rollback_when_bundle_cannot_be_saved(self):
        with self.app.store.db(immediate=True) as db:
            db.execute("""
                CREATE TRIGGER deny_bundle_insert BEFORE INSERT ON backtest_bundle
                BEGIN
                    SELECT RAISE(ABORT, 'injected bundle storage failure');
                END
            """)
        prior = self.app.store.versions()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "injected bundle storage failure"):
            self.app.run_research_report(dict(self.rules, size_pct=72), SPOT_SETTINGS, self.version["id"])
        self.assertEqual(self.app.store.versions(), prior)
        self.assertEqual(self.app.store.backtests(), [])
