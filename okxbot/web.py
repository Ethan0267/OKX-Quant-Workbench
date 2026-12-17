"""Loopback-only HTTP service for the workbench."""

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from .backtest import MAX_BARS, SAMPLE_END, SAMPLE_START, day_start, sample_candles
from .execution import LIMIT_KEYS
from .chatgpt_login import CALLBACK
from .keychain import Keychain
from .replay_bundle import capture_backtest, result_digest, verify_backtest
from .okx import OKX, now_ms
from .portfolio_api import portfolio_api
from .optimization import cost_stress, optimize, parameters
from .performance import analyze, supported_report
from .research import OpenAIClient, Research
from .store import Store, as_json
from .strategy import BARS, EXAMPLE_ID, HOUR, UserError, requires_research
from .trader import Trader

STATIC = Path(__file__).parent / "static"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/charts.js": ("charts.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/research.js": ("research.js", "text/javascript; charset=utf-8"),
    "/portfolio.js": ("portfolio.js", "text/javascript; charset=utf-8"),
    "/performance.js": ("performance.js", "text/javascript; charset=utf-8"),
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    ),
}


class App:
    def __init__(self, data_dir, market=None, vault=None, broker=OKX, clock=now_ms, research_provider=OpenAIClient):
        self.store = Store(Path(data_dir) / "workbench.sqlite3")
        self.market = market or OKX()
        self.clock = clock
        vault = vault if vault is not None else Keychain(self.store.instance)
        self.trader = Trader(self.store, vault, self.market, broker, clock)
        self.research = Research(self.store, vault, self.run_research_report, research_provider)

    def bootstrap(self):
        end = day_start(SAMPLE_END, "样例结束日期") + 24 * HOUR
        return {
            "versions": self.store.versions(),
            "bars": {key: value[1] for key, value in BARS.items()},
            "bar_steps": {key: value[0] for key, value in BARS.items()},
            "max_bars": MAX_BARS,
            "sample": {
                "version": EXAMPLE_ID, "start": SAMPLE_START, "end": SAMPLE_END,
                "chart": [candle.row() for candle in sample_candles(end - 52 * HOUR, end)],
            },
        }

    def run_report(self, version, raw):
        if version["strategy"].get("market"):
            raise UserError("请在对话回测中配置该市场的参数。")
        fields = ("start", "end", "initial", "fee_pct", "slip_pct", "source", "model", "fill_pct", *LIMIT_KEYS)
        settings = {key: raw[key] for key in fields if key in raw}
        result, bundle, provenance = capture_backtest("spot", version["strategy"], settings, self.market, self.clock())
        return self.store.save_backtest(dict(result, version=version, provenance=provenance), self.clock(), bundle)

    def run_market_report(self, strategy, settings, previous_id=None):
        return self.run_research_report(strategy, settings, previous_id)

    def run_research_report(self, strategy, settings, previous_id=None):
        if not strategy.get("market") and requires_research(strategy):
            strategy = dict(strategy, market="spot")
        kind = "spot" if strategy.get("market") in (None, "spot") else "market"
        snapshot = self.store.instrument_snapshot if kind == "market" else None
        result, bundle, provenance = capture_backtest(kind, strategy, settings, self.market, self.clock(), snapshot)
        return self.store.save_research_backtest(strategy, dict(result, provenance=provenance),
                                                 self.clock(), bundle, previous_id)

    def verify_report(self, report_id):
        bundle = self.store.backtest_bundle(report_id)
        report = self.store.backtest(report_id)
        provenance = report.get("provenance")
        if not isinstance(provenance, dict):
            raise UserError("回测报告缺少输入与结果校验信息。")
        if not isinstance(bundle, dict) or bundle.get("strategy") != report.get("version", {}).get("strategy"):
            raise UserError("报告中的策略规则与已保存的回测输入不一致，请核对备份。")
        engine_result = {key: value for key, value in report.items()
                         if key not in ("id", "created", "version", "provenance")}
        if result_digest(engine_result) != provenance.get("result_sha256"):
            raise UserError("已保存的回测结果校验失败，请核对备份。")
        return verify_backtest(bundle, provenance)

    def api(self, method, path, raw):
        if method=="POST" and path=="/api/portfolio":
            return 200, portfolio_api(self,raw)
        if method == "GET" and path == "/api/research/instruments":
            return 200, self.market.spot_catalog()
        if method == "GET" and path.startswith("/api/research/catalog/"):
            kind, _, family = path.removeprefix("/api/research/catalog/").partition("/")
            if kind in ("FUTURES", "OPTION"):
                rows = self.market.catalog_rows(kind, family)
                self.store.remember_instruments(kind, rows)
                archived = self.store.expired_instruments(kind, family, self.clock())
                return 200, self.market.catalog_summary(kind, archived + rows)
            return 200, self.market.catalog(kind, family)
        if method == "GET" and path == "/api/bootstrap":
            return 200, self.bootstrap()
        if method == "POST" and path == "/api/versions":
            return 201, self.store.save(raw.get("strategy"), raw.get("parent"), self.clock())
        if method == "POST" and path == "/api/backtest":
            version = self.store.version(raw.get("version"))
            return 200, self.run_report(version, raw)
        if method == "GET" and path == "/api/backtests":
            return 200, self.store.backtests()
        if path.startswith("/api/backtests/"):
            report_id, slash, action = path.removeprefix("/api/backtests/").partition("/")
            if method == "GET" and not slash:
                return 200, self.store.backtest(report_id)
            if method == "GET" and action == "bundle":
                return 200, self.store.backtest_bundle(report_id)
            if method == "POST" and action == "verify":
                return 200, self.verify_report(report_id)
            if method == "GET" and action == "performance":
                report = self.store.backtest(report_id)
                if not supported_report(report):
                    raise UserError("绩效分析暂支持普通现货和加密货币永续。")
                return 200, dict(analyze(report), parameters=[
                    {"key": key, "label": label, "value": value}
                    for key, label, value in parameters(report["version"]["strategy"])
                ])
            if method == "POST" and action == "explain":
                report = self.store.backtest(report_id)
                if not supported_report(report):
                    raise UserError("报告解读暂支持普通现货和加密货币永续。")
                return 200, self.research.explain_report(raw.get("provider", "chatgpt"), report, analyze(report))
            if action == "experiments":
                if method == "GET":
                    self.store.backtest(report_id)
                    return 200, self.store.experiments(report_id)
                if method == "POST":
                    report = self.store.backtest(report_id)
                    mode = raw.get("mode")
                    try:
                        runner = cost_stress if mode == "cost" else optimize
                        result = runner(report, self.store.backtest_bundle(report_id), raw)
                    except UserError as error:
                        result = {"mode": mode if mode in ("rolling", "holdout", "cost") else "holdout",
                                  "error": str(error), "outcome": "failed"}
                    return 200, self.store.save_experiment(report_id, result, self.clock())
            if method == "GET" and action.startswith("experiments/"):
                return 200, self.store.experiments(report_id, action.removeprefix("experiments/"))
        if path == "/api/research/settings":
            if method == "GET":
                return 200, self.research.settings()
            if method == "POST":
                return 200, self.research.connect(raw)
        if method == "GET" and path == "/api/research/chatgpt":
            return 200, self.research.chatgpt.status()
        if method == "POST" and path == "/api/research/chat":
            return 200, self.research.chat(raw)
        if method == "POST" and path == "/api/research/backtest":
            return 200, self.research.backtest(raw)
        parts = path.split("/")
        if path == "/api/trade/demo/audit" and method == "GET":
            return 200, self.trader.demo_audit()
        if path == "/api/trade/demo/emergency" and method == "POST":
            return 200, self.trader.emergency_stop_demo()
        if path == "/api/trade/demo/clear-emergency" and method == "POST":
            return 200, self.trader.clear_demo_emergency()
        if parts[:3] == ["", "api", "trade"] and len(parts) in (4, 5):
            trader = self.trader
            mode = trader.mode(parts[3])
            if method == "GET" and len(parts) == 4:
                return 200, trader.status(mode)
            if method == "POST" and len(parts) == 5:
                action = parts[4]
                if action == "confirm" and mode == "live":
                    return 200, trader.prepare_live(raw)
                if action == "connect":
                    return 200, trader.test_connection(mode, raw)
                if action == "start":
                    return 200, trader.start(mode, raw)
                if action == "pause":
                    return 200, trader.pause(mode)
                if action == "stop":
                    return 200, trader.stop(mode)
                if action == "recover":
                    return 200, trader.recover_order(mode, raw.get("order"))
                if action == "cancel":
                    return 200, trader.cancel(mode)
                if action == "reconcile":
                    return 200, trader.tick(mode, reconcile_only=True)
        return 404, {"error": "找不到该页面或操作。"}

    def response(self, method, path, raw=None):
        if method == "GET" and path in ASSETS:
            file, mime = ASSETS[path]
            return 200, mime, (STATIC / file).read_bytes()
        if method == "GET" and path == "/favicon.ico":
            return 204, "text/plain", b""
        try:
            status, result = self.api(method, path, raw or {})
            return status, "application/json; charset=utf-8", as_json(result).encode()
        except UserError as exc:
            return self.error(400, str(exc))
        except Exception:
            logging.exception("Local workbench request failed")
            return self.error(500, "本机服务处理异常，请查看运行终端并重试。")

    @staticmethod
    def error(code, message):
        return code, "application/json; charset=utf-8", as_json({"error": message}).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "OKXWorkbench/1"

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def dispatch(self, method):
        app = self.server.app
        port = self.server.server_port
        authorities = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host")
        if host not in authorities:
            self.send_payload(app.error(403, "请从本机地址打开交易台。"))
            return
        url = urlsplit(self.path)
        path = url.path
        if method == "GET" and path == CALLBACK:
            if host != f"127.0.0.1:{port}":
                self.send_payload(app.error(403, "请使用本机回环地址完成授权。"))
                return
            try:
                query = dict(parse_qsl(url.query, max_num_fields=16))
                app.research.chatgpt.complete(query)
            except (ValueError, UserError) as error:
                app.research.chatgpt.message = str(error) if isinstance(error, UserError) else "授权回调格式无效。"
            self.send_response(303)
            self.send_header("Location", "/#research")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = None
        if method == "POST":
            if (self.headers.get("Origin") != f"http://{host}"
                    or self.headers.get("X-Workbench-Request") != "1"
                    or self.headers.get_content_type() != "application/json"):
                self.send_payload(app.error(403, "只接受本机交易台页面发出的操作。请刷新页面后重试。"))
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 65_536:
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, OSError):
                self.send_payload(app.error(400, "请求格式有误，请刷新页面后重试。"))
                return
        if method == "POST" and path == "/api/research/chatgpt/login":
            try:
                self.send_payload((200, "application/json; charset=utf-8",
                                   as_json(app.research.chatgpt.begin(port)).encode()))
            except UserError as error:
                self.send_payload(app.error(400, str(error)))
            return
        self.send_payload(app.response(method, path, body))

    def send_payload(self, response):
        status, mime, payload = response
        self.send_response(status)
        for header, value in SECURITY_HEADERS.items():
            self.send_header(header, value)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format, *args):
        return


class Server(ThreadingHTTPServer):
    def __init__(self, port, app):
        self.app = app
        super().__init__(("127.0.0.1", port), Handler)
