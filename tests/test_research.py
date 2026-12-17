import copy
from dataclasses import replace
from io import BytesIO
import json
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from okxbot.backtest import SAMPLE_INSTRUMENT, sample_candles
from okxbot.research import DEFAULT_MODEL, OpenAIClient
from okxbot.strategy import BARS, EXAMPLE, HOUR, UserError
from okxbot.web import App
from test_workbench import Clock, Vault


def strategy_plan(pair):
    draft = copy.deepcopy(EXAMPLE)
    draft.update(name="对话双均线", stop_gain=0, stop_loss=0)
    return {
        "action": "strategy", "reply": "按快慢均线的交叉判断进出场。",
        "assumptions": ["使用已收盘 K 线"], "strategy": draft,
        "pair": pair, "bar": "1H",
        "backtest": {"start": "2025-04-01", "end": "2025-04-30"},
    }


class PublicMarket:
    def __init__(self):
        self.history_pairs = []
        self.available = True

    def history(self, pair, bar, start, end):
        self.history_pairs.append(pair)
        if not self.available:
            raise UserError("无法连接 OKX。")
        step = BARS[bar][0]
        rows = [replace(candle, volume=1_000) for candle in sample_candles(start, end)]
        if step < HOUR:
            return [replace(candle, ts=candle.ts + offset) for candle in rows
                    for offset in range(0, HOUR, step) if candle.ts + offset < end]
        return rows

    def instrument(self, pair):
        base, quote = pair.split("-")
        return replace(SAMPLE_INSTRUMENT, base=base, quote=quote)


class OpenAIAdapterTests(unittest.TestCase):
    def test_responses_request_uses_strict_schema_and_reads_output_text(self):
        calls = []
        expected = strategy_plan("ETH-USDT")

        def open_request(request, timeout):
            calls.append(request)
            return BytesIO(json.dumps({
                "status": "completed",
                "output": [
                    {"type": "reasoning", "summary": []},
                    {"type": "message", "content": [{"type": "output_text", "text": json.dumps(expected)}]},
                ],
            }).encode())

        key = "test-openai-key"
        model = OpenAIClient(key, opener=SimpleNamespace(open=open_request))
        plan = model.plan(DEFAULT_MODEL, {}, [{"role": "user", "content": "用 ETH-USDT 回测双均线"}])
        self.assertEqual(plan, expected)
        request = calls[0]
        self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {key}")
        body = json.loads(request.data)
        self.assertEqual(body["model"], DEFAULT_MODEL)
        self.assertTrue(body["text"]["format"]["strict"])
        self.assertFalse(body["store"])
        self.assertNotIn("tools", body)
        self.assertNotIn(key.encode(), request.data)


class ResearchFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Vault()
        self.market = PublicMarket()
        self.plans = []
        self.calls = []

        def plan(model, context, messages):
            self.calls.append((context, messages))
            return self.plans.pop(0)

        self.app = App(self.temp.name, market=self.market, vault=self.vault, clock=Clock(),
                       research_provider=lambda key: SimpleNamespace(plan=plan))
        status, settings = self.api("POST", "/api/research/settings", {"key": "test-key"})
        self.assertEqual(status, 200)
        self.assertEqual(settings, {"configured": True, "model": DEFAULT_MODEL})

    def api(self, method, path, body=None):
        status, _, data = self.app.response(method, path, body)
        return status, json.loads(data)

    def draft(self, **extra):
        self.plans.append(strategy_plan("BTC-USDT"))
        status, result = self.api("POST", "/api/research/chat", {"idea": "测试双均线", **extra})
        self.assertEqual(status, 200)
        return result["draft"]["strategy"]

    def test_chat_ignores_backtest_settings_and_produces_only_draft(self):
        draft = self.draft(settings={"pair": "ETH-USDT", "bar": "15m"})
        self.assertNotIn("pair", draft)
        self.assertNotIn("bar", draft)
        self.assertEqual(self.market.history_pairs, [])
        self.assertEqual(self.app.store.backtests(), [])
        self.assertEqual(len(self.app.store.versions()), 1)
        self.assertNotIn("current_settings", self.calls[-1][0])

    def test_unsupported_strategy_asks_for_clarification_and_leaves_no_version(self):
        self.plans.append({"action": "clarify", "strategy": None, "assumptions": [],
                           "reply": "支持单品种收盘信号。是否接受改用单品种条件？"})
        status, result = self.api("POST", "/api/research/chat", {"idea": "两个币做盘中配对套利"})
        self.assertEqual(status, 200)
        self.assertIn("是否", result["reply"])
        self.assertNotIn("draft", result)
        self.assertEqual(self.app.store.backtests(), [])
        self.assertEqual(len(self.app.store.versions()), 1)

    def test_explanation_resolves_references_from_the_saved_report(self):
        draft = self.draft()
        status, result = self.api("POST", "/api/research/backtest", {
            "strategy": draft, "settings": {"pair": "ETH-USDT", "bar": "1H", "start": "2025-04-01",
                "end": "2025-04-07", "initial": 5000, "fee_pct": 0, "slip_pct": 0},
        })
        self.assertEqual(status, 200)
        report = result["report"]
        path = f"/api/backtests/{report['id']}/explain"
        self.plans.append({"action": "answer", "reply": "本段的[net_return_pct]，手续费为[fees]。"})
        status, explained = self.api("POST", path, {"provider": "api"})
        self.assertEqual(status, 200)
        self.assertIn("手续费（0 USDT）", explained["reply"])
        self.assertEqual(explained["report_id"], report["id"])
        facts = self.calls[-1][0]
        self.assertEqual(list(facts), ["report_facts"])
        self.assertEqual(explained["references"][1], facts["report_facts"]["fees"])
        self.plans.append({"action": "answer", "reply": "回测赚了123%，见[unknown]。"})
        status, result = self.api("POST", path, {"provider": "api"})
        self.assertEqual(status, 400)
        self.assertIn("核对", result["error"])

    def test_backtest_requires_all_right_panel_values(self):
        draft = self.draft()
        settings = {"pair": "ETH-USDT", "bar": "15m", "start": "2025-04-01", "end": "2025-04-07",
                    "initial": 5000, "fee_pct": 0, "slip_pct": 0}
        for key in settings:
            status, _ = self.api("POST", "/api/research/backtest", {
                "strategy": draft, "settings": {name: value for name, value in settings.items() if name != key},
            })
            self.assertEqual(status, 400, key)
        self.assertEqual(self.market.history_pairs, [])
        self.assertEqual(len(self.app.store.versions()), 1)

    def test_nonspot_market_cannot_run_even_with_valid_spot_pair(self):
        draft = self.draft()
        settings = {"pair": "ETH-USDT", "bar": "15m", "start": "2025-04-01", "end": "2025-04-07",
                    "initial": 5000, "fee_pct": 0, "slip_pct": 0}
        for market in ("margin", "futures", "tradfi", "options"):
            status, _ = self.api("POST", "/api/research/backtest", {
                "strategy": draft, "settings": {**settings, "market": market},
            })
            self.assertEqual(status, 400, market)
        self.assertEqual(self.market.history_pairs, [])
        self.assertEqual(len(self.app.store.versions()), 1)

    def test_manual_settings_run_engine_and_save_report(self):
        draft = self.draft()
        status, result = self.api("POST", "/api/research/backtest", {
            "strategy": draft, "settings": {"pair": "ETH/USDT", "bar": "15m", "start": "2025-04-01",
                "end": "2025-04-07", "initial": 5000, "fee_pct": 0, "slip_pct": 0},
        })
        self.assertEqual(status, 200)
        self.assertEqual(self.market.history_pairs, ["ETH-USDT"])
        self.assertEqual(result["version"]["strategy"]["pair"], "ETH-USDT")
        self.assertEqual(result["version"]["strategy"]["bar"], "15m")
        report = result["report"]
        self.assertEqual(report["settings"]["source"], "okx")
        self.assertEqual(report["settings"]["initial"], 5000)
        status, full = self.api("GET", f"/api/backtests/{report['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(len(full["candles"]), 672)
        self.assertEqual(full["metrics"], report["metrics"])
        self.assertEqual(len(self.calls), 1)

    def test_retry_keeps_strategy_version_and_failed_run_leaves_no_version(self):
        settings = {"pair": "ETH-USDT", "bar": "1H", "start": "2025-04-01", "end": "2025-04-03",
                    "initial": 5000, "fee_pct": 0, "slip_pct": 0}
        draft = self.draft()
        body = {"strategy": draft, "settings": settings}
        self.market.available = False
        self.assertEqual(self.api("POST", "/api/research/backtest", body)[0], 400)
        self.assertEqual(len(self.app.store.versions()), 1)
        self.assertEqual(self.app.store.backtests(), [])

        self.market.available = True
        status, first = self.api("POST", "/api/research/backtest", body)
        self.assertEqual(status, 200)
        parent = first["version"]["id"]
        status, repeated = self.api("POST", "/api/research/backtest",
                                    dict(body, settings=dict(settings, initial=6000), version=parent))
        self.assertEqual(status, 200)
        self.assertEqual(repeated["version"]["id"], parent)
        self.assertEqual(repeated["report"]["provenance"]["data_sha256"], first["report"]["provenance"]["data_sha256"])
        self.assertNotEqual(repeated["report"]["provenance"]["input_sha256"], first["report"]["provenance"]["input_sha256"])
        status, changed = self.api("POST", "/api/research/backtest",
                                   dict(body, strategy=dict(draft, size_pct=67), version=parent))
        self.assertEqual(status, 200)
        self.assertEqual(changed["version"]["revision"], 2)
        self.assertEqual(changed["version"]["parent"], parent)
        self.assertEqual(changed["version"]["family"], first["version"]["family"])
