"""Background spot execution, with persisted intents and exchange reconciliation."""

from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import time

from .execution import PRICE_BUFFER, buy_budget, quantum, read_limits
from .demo_risk import DemoRisk, demo_order_allowed
from .okx import (ApiError, Balance, DEFINITE_REJECTIONS, MODES, OKX, ORDER_TTL_MS, ZERO,
                  decimal, now_ms, positive, timestamp, wire)
from .store import Book, OPEN_STATES, TERMINAL_STATES
from .strategy import BARS, DAY, Signal, Signals, UserError, boundary, check_continuity, warmup_size

OPEN_WINDOW_MS = 60_000
ORDER_REPORT_DELAY_MS = 60_000
POLL_SECONDS = 9
HEARTBEAT_TIMEOUT = 45
MAX_RECOVERY_BARS = 1000
DEMO_EXIT_RETRY_DELAY = 10_000
DEMO_EXIT_RETRY_LIMIT = 3
DEMO_EXIT_RETRY_WINDOW = 300_000
MISSING_BALANCE = Balance(ZERO, ZERO)


def fingerprint(credentials):
    return hashlib.sha256(credentials["key"].encode()).hexdigest()


def credentials_from(raw):
    result = {}
    for key, label in (("key", "API Key"), ("secret", "Secret Key"), ("passphrase", "Passphrase")):
        value = raw.get(key)
        if not isinstance(value, str) or not 1 <= len(value) <= 256 or any(not 33 <= ord(c) <= 126 for c in value):
            raise UserError(f"请填写有效的 {label}，去掉首尾空格。")
        result[key] = value
    return result


class Trader:
    def __init__(self, store, vault, market=None, broker=OKX, clock=now_ms):
        self.store, self.vault = store, vault
        self.market = market or OKX()
        self.broker = broker
        self.clock = clock
        self.started_at = clock()
        self.worker_started = time.monotonic()
        self.locks = {mode: threading.RLock() for mode in MODES}
        self.control_lock = threading.Lock()
        self.suspending = dict.fromkeys(MODES, 0)
        self.heartbeat = {}
        self.worker_failed = set()
        self.review_required = set()
        self.credential_lock = threading.Lock()
        self.confirmation = None
        self.needs_recovery = set(MODES)
        self.stop_event = threading.Event()
        self.demo_wake = threading.Event()
        self.demo_risk = DemoRisk(store, clock)
        for mode in MODES:
            state = self.store.runner(mode)
            if state.get("version"):
                state.update(status="checking", message="服务已重启，正在核对挂单、成交和余额。")
                if mode == "live":
                    state["stopped"] = True
                self.store.update_runner(state)

    @staticmethod
    def mode(value):
        if value not in MODES:
            raise UserError("请选择模拟盘或实盘。")
        return value

    def prefix(self, mode):
        return f"Q{mode[0].upper()}{self.store.instance[:10]}"

    def start_workers(self):
        for mode in MODES:
            thread = threading.Thread(target=self.loop, args=(mode,), name=f"okx-{mode}", daemon=True)
            thread.start()

    def close(self):
        self.stop_event.set()
        self.demo_wake.set()

    def loop(self, mode):
        while not self.stop_event.is_set():
            if mode == "demo":
                self.demo_wake.clear()
            try:
                self.tick(mode)
            except Exception:
                with self.locks[mode]:
                    self.worker_failed.add(mode)
                    self.needs_recovery.add(mode)
                    if mode == "live":
                        with self.control_lock:
                            self.confirmation = None
                            self.review_required.add(mode)
                logging.exception("OKX %s runner check failed", mode)
            (self.demo_wake if mode == "demo" else self.stop_event).wait(POLL_SECONDS)

    def emergency_stop_demo(self):
        emergency = self.demo_risk.stop()
        self.demo_wake.set()
        return emergency

    def test_connection(self, mode, raw):
        self.mode(mode)
        with self.credential_lock, self.locks[mode]:
            old = self.store.credential(mode)
            replacing = any(raw.get(field) for field in ("key", "secret", "passphrase"))
            credentials = credentials_from(raw) if replacing else self.vault.load(mode)
            if not credentials:
                raise UserError("请填写该模式的 API Key、Secret Key 和 Passphrase。")
            key_id = fingerprint(credentials)
            other = self.store.credential("live" if mode == "demo" else "demo")
            if other and other["fingerprint"] == key_id:
                raise UserError("模拟盘和实盘需要使用各自创建的 API Key。")
            client = self.broker(mode, credentials)
            uid = client.account()
            state = self.store.runner(mode)
            if state.get("uid") and state["uid"] != uid:
                raise UserError("该模式已绑定一个 OKX 账户。请使用同一账户的凭证，以保留机器人仓位和订单归属。")
            client.balances()
            if replacing:
                self.vault.save(mode, credentials)
            elif old and old["fingerprint"] != key_id:
                raise UserError("钥匙串中的 API Key 已变化，请重新填写凭证并测试。")
            checked = self.clock()
            self.store.save_credential(mode, uid, key_id, checked)
            self.needs_recovery.add(mode)
            if mode == "live" and replacing:
                with self.control_lock:
                    self.confirmation = None
            return {"configured": True, "tested": checked}

    def client(self, state):
        mode = state["mode"]
        meta = self.store.credential(mode)
        if not meta:
            raise UserError("请先填写凭证并测试连接。")
        credentials = self.vault.load(mode)
        if not credentials or meta["fingerprint"] != fingerprint(credentials):
            raise UserError("钥匙串凭证缺失或已变化，请重新填写并测试连接。")
        client = self.broker(mode, credentials)
        if client.account() != state.get("uid", meta["uid"]):
            raise UserError("OKX 登录账户与机器人所属账户不一致，已暂停委托。")
        return client

    def configuration(self, mode, raw):
        version = self.store.version(raw.get("version"))
        if version["strategy"].get("market"):
            raise UserError("模拟盘和实盘当前接收普通现货版本。")
        meta = self.store.credential(mode)
        if not meta:
            raise UserError("请先测试并保存该模式的 OKX 凭证。")
        return {
            "version": version["id"], "pair": version["strategy"]["pair"], "bar": version["strategy"]["bar"],
            "name": version["strategy"]["name"], "revision": version["revision"], "limits": read_limits(raw),
            "uid": meta["uid"], "fingerprint": meta["fingerprint"],
        }

    def prepare_live(self, raw):
        with self.locks["live"]:
            config = self.configuration("live", raw)
            expires = self.clock() + 120_000
            token = secrets.token_urlsafe(24)
            with self.control_lock:
                if self.suspending["live"]:
                    raise UserError("正在应用暂停或停止指令，请稍后重新核对。")
                self.confirmation = (token, config, expires)
            return {"token": token, "expires": expires, **self.public_config(config)}

    @staticmethod
    def public_config(config):
        return {key: config[key] for key in ("version", "pair", "bar", "name", "revision", "limits")}

    def start(self, mode, raw):
        self.mode(mode)
        with self.locks[mode]:
            if mode == "demo" and self.demo_risk.halted.is_set():
                raise UserError("模拟盘处于紧急停止。请先核对委托和持仓，再解除紧急停止。")
            config = self.configuration(mode, raw)
            now = self.clock()
            state = self.store.runner(mode)
            previous_pair = state.get("pair")
            if previous_pair and self.store.unsettled(mode, previous_pair):
                raise UserError("还有机器人委托待确认。请先对账或撤销挂单，再替换运行版本。")
            if previous_pair and state.get("version") != config["version"]:
                base = previous_pair.split("-")[0]
                position = self.store.books(mode, base, boundary(now, DAY)).get(previous_pair, Book())
                minimum = Decimal(state.get("minimum", "0"))
                holding = position.qty > ZERO and position.qty >= minimum
                if previous_pair != config["pair"]:
                    if holding:
                        raise UserError("旧交易对仍有机器人仓位。请等待该仓位平仓，再切换交易对。")
                    if state["status"] in ("blocked", "checking"):
                        raise UserError("旧交易对尚未完成对账，请先处理该交易对的异常。")
                elif holding and not state.get("exit_latch"):
                    old_step = BARS[state["bar"]][0]
                    if state["cursor"] < boundary(now, old_step) - old_step:
                        raise UserError("旧版本还有未检查的持仓退出信号。请恢复旧版本完成检查后，再切换策略。")
            step = BARS[config["bar"]][0]
            same_version = state.get("version") == config["version"]
            new_state = {
                "mode": mode, **self.public_config(config), "uid": config["uid"],
                "status": "checking", "message": "正在核对 OKX 挂单、成交和余额。",
                "paused": False, "stopped": False,
                "cursor": state["cursor"] if same_version else boundary(now, step) - step, "started": now,
                "last_signal": state.get("last_signal") if previous_pair == config["pair"] else None,
                "exit_latch": state.get("exit_latch") if previous_pair == config["pair"] else None,
                "exit_signal_ts": state.get("exit_signal_ts") if previous_pair == config["pair"] else None,
            }
            if mode == "demo" and previous_pair == config["pair"] and state.get("exit_retry"):
                new_state["exit_retry"] = state["exit_retry"]
            with self.control_lock:
                if self.suspending[mode]:
                    raise UserError("正在应用暂停或停止指令，请稍后重新核对。")
                if mode == "live":
                    confirmation = self.confirmation
                    if (not confirmation or confirmation[0] != raw.get("token") or confirmation[1] != config
                            or confirmation[2] <= self.clock()):
                        raise UserError("请重新核对交易对、策略版本和风控限额，并确认启动实盘。")
                    self.confirmation = None
            self.store.update_runner(new_state)
            self.review_required.discard(mode)
            self.heartbeat[mode] = time.monotonic()
            self.worker_failed.discard(mode)
            self.needs_recovery.add(mode)
            return self.status(mode)

    def status(self, mode):
        self.mode(mode)
        state = self.store.runner(mode)
        credential = self.store.credential(mode)
        state.pop("uid", None)
        state.update(configured=bool(credential), tested=credential["tested"] if credential else None)
        if state.get("pair"):
            state["orders"], state["fills"] = self.store.details(mode, state["pair"])
            with self.control_lock:
                suspending = self.suspending[mode]
            if suspending:
                state.update(status="stopping", message="正在应用暂停或停止指令，已登记的在途委托仍需核对。")
            elif mode in self.worker_failed or time.monotonic() - self.heartbeat.get(mode, self.worker_started) > HEARTBEAT_TIMEOUT:
                state.update(status="offline", message="后台检查失败或长时间未完成。请核对机器人仓位和在途委托。")
            elif mode == "live" and state.get("stopped") and state["status"] == "stopped":
                state["message"] = "自动开仓和平仓已关闭。重新启动实盘需要确认。"
        else:
            state.update(orders=[], fills=[])
        if mode == "demo":
            state["emergency"] = self.demo_risk.snapshot()
            if state.get("account_risk", {}).get("day") != boundary(self.clock(), DAY):
                state.pop("account_risk", None)
            if state["emergency"]["active"]:
                state["stopped"] = True
                report = state.get("emergency_report", {})
                if report.get("requested") != state["emergency"]["requested"]:
                    report = {}
                state["emergency"]["report"] = report
                if not report.get("complete") and state["status"] in ("idle", "ready", "stopped"):
                    state.update(status="waiting", message="已拦截新委托，后台正在撤销机器人挂单并核对成交。")
            state.pop("emergency_report", None)
        return state

    def clear_demo_emergency(self):
        generation = self.demo_risk.generation
        with self.locks["demo"]:
            if not self.demo_risk.halted.is_set():
                raise UserError("当前没有模拟盘紧急停止需要解除。")
            state = self.store.runner("demo")
            if state.get("version") or self.store.credential("demo") or self.store.demo_has_unsettled():
                report = state.get("emergency_report", {})
                if report.get("requested") != self.demo_risk.snapshot()["requested"] or not report.get("complete"):
                    raise UserError("还有对账异常或在途委托。请先查清，再解除紧急停止。")
                status = self.tick("demo", reconcile_only=True)
                if not status["emergency"]["report"].get("complete"):
                    raise UserError("还有对账异常或在途委托。请先查清，再解除紧急停止。")
                state = self.store.runner("demo")
            state["stopped"] = True
            state.pop("emergency_report", None)
            state["message"] = ""
            self.store.update_runner(state)
            self.demo_risk.clear(generation)
            return self.status("demo")

    def demo_audit(self):
        state = self.status("demo")
        return dict(self.store.demo_audit(state.get("pair")), pair=state.get("pair"),
                    position_check=state.get("position_check"), emergency=state["emergency"],
                    account_risk=state.get("account_risk"), reconcile_status=state["status"],
                    message=state.get("message", ""))

    def pause(self, mode):
        return self.suspend(mode, stopped=False)

    def stop(self, mode):
        return self.suspend(mode, stopped=True)

    def suspend(self, mode, stopped):
        self.mode(mode)
        requested = self.clock() if mode == "demo" and stopped else None
        with self.control_lock:
            self.suspending[mode] += 1
            if mode == "live":
                self.confirmation = None
        try:
            with self.locks[mode]:
                try:
                    state = self.store.runner(mode)
                    if not state.get("version"):
                        raise UserError("当前没有已启动的策略。")
                    if stopped:
                        state["stopped"] = True
                        if requested is not None:
                            state.update(stop_requested_at=requested, stop_effective_at=self.clock())
                        if state["status"] == "ready":
                            state["status"] = "stopped"
                    else:
                        state["paused"] = True
                    self.store.update_runner(state)
                except (OSError, sqlite3.Error):
                    self.review_required.add(mode)
                    self.worker_failed.add(mode)
                    raise
        finally:
            with self.control_lock:
                self.suspending[mode] -= 1
        return self.status(mode)

    def recover_order(self, mode, order_id):
        self.mode(mode)
        if not isinstance(order_id, str) or not self.owns_id(mode, order_id) or len(order_id) != 32:
            raise UserError("请选择本机器人的待确认委托。")
        with self.locks[mode]:
            state = self.store.runner(mode)
            order = self.store.find_order(mode, order_id, "")
            if not order or order["pair"] != state.get("pair") or order["settled"]:
                raise UserError("这笔委托已处理或不属于当前交易对，请刷新订单状态。")
            self.stop(mode)
            client = self.client(state)
            remote = client.order(order["pair"], order_id)
            if remote is None:
                remote = self.find_order_for_recovery(client, order)
            if remote is not None:
                self.sync_order(client, order, remote)
                message = "已找到 OKX 委托，按交易所回报更新订单。"
            else:
                balances = client.balances()
                instrument = client.instrument(order["pair"])
                self.sync_position(state, balances, instrument, boundary(self.clock(), DAY))
                message = "已核对 OKX 挂单、历史委托、成交和余额，查无该笔委托，已结束等待。"
                self.store.update_order(order_id, "no_record", self.clock(), message, settled=True)
            self.needs_recovery.add(mode)
            return {"status": self.tick(mode, reconcile_only=True), "message": message}

    def find_order_for_recovery(self, client, order):
        pair, client_id = order["pair"], order["id"]
        exchange_now = self.market.server_time()
        expiry = json.loads(order["payload"]).get("expires_at")
        if expiry is None:
            # An older process could have sent the order just before this process acquired the database.
            begin = order["candle_close"] - ORDER_REPORT_DELAY_MS
            expiry = max(order["updated"], self.started_at) + ORDER_TTL_MS
        else:
            begin = expiry - ORDER_TTL_MS - ORDER_REPORT_DELAY_MS
        if exchange_now < expiry + ORDER_REPORT_DELAY_MS:
            raise UserError("委托请求有效期刚结束或尚未结束，请稍等约 1 分钟后再核实。")
        if begin < exchange_now - 89 * DAY:
            raise UserError("这笔委托已超出 OKX 成交查询范围，请先核对交易所导出的成交记录。")

        def belongs(row):
            return row.get("clOrdId") == client_id or bool(order["remote_id"] and row.get("ordId") == order["remote_id"])

        remote = next((row for row in client.pending(pair) if belongs(row)), None)
        if remote is None:
            remote = next((row for row in client.order_history(pair, begin, exchange_now,
                                                               archive=begin <= exchange_now - 7 * DAY)
                           if belongs(row)), None)
        if remote is not None:
            return remote
        if (any(belongs(row) for row in client.recent_fills(pair))
                or any(belongs(row) for row in client.fills_between(pair, begin, exchange_now))):
            raise UserError("OKX 已返回这笔委托的成交记录，请等待完整委托回报后再核实。")
        if order["state"] not in ("unknown", "submitting") or order["remote_id"] or self.store.fill_size(client_id):
            raise UserError("本地已登记该笔委托的交易所回报，请继续核对原委托，避免遗漏成交。")
        return client.order(pair, client_id)

    def tick(self, mode, reconcile_only=False):
        self.mode(mode)
        with self.locks[mode]:
            state = self.store.runner(mode)
            emergency = mode == "demo" and self.demo_risk.halted.is_set()
            if not state.get("version") and not emergency:
                return self.status(mode)
            if mode in self.review_required:
                state["stopped"] = True
            previous_signal = state.get("last_signal")
            previous_issue = state.get("demo_issue")
            error_kind = None
            try:
                if emergency:
                    self.reconcile_demo_emergency(state)
                else:
                    self.step(state, reconcile_only, deadline=time.monotonic() + HEARTBEAT_TIMEOUT)
            except UserError as exc:
                self.needs_recovery.add(mode)
                state.update(status="blocked", message=str(exc))
                if mode == "demo" and isinstance(exc, ApiError) and exc.code == "network":
                    error_kind = "network"
            except Exception:
                logging.exception("OKX %s runner reconciliation failed", mode)
                self.needs_recovery.add(mode)
                state.update(status="blocked", message="后台对账异常，已暂停新委托。请查看运行终端后重试。")
            if mode == "demo":
                self.demo_risk.observe(state, previous_issue, error_kind)
                if state.get("last_signal") is not None and state["last_signal"] != previous_signal:
                    self.store.demo_signals(state, self.clock())
            self.store.update_runner(state)
            if not reconcile_only:
                self.heartbeat[mode] = time.monotonic()
                self.worker_failed.discard(mode)
            return self.status(mode)

    def reconcile_demo_emergency(self, state):
        requested = self.demo_risk.snapshot()["requested"]
        state.update(stopped=True, emergency_report={"requested": requested, "complete": False})
        if not self.store.credential("demo") and not self.store.demo_has_unsettled():
            state.update(status="stopped", message="紧急停止已生效。当前没有已连接的模拟盘账户。")
            state["emergency_report"]["complete"] = True
            return
        client = self.client(state)
        count, errors = self.cancel_demo_orders(client, self.store.unsettled("demo"), recover_missing=True)
        if count:
            self.store.demo_risk_update(self.clock(), "emergency_cancel",
                                        f"OKX 已受理 {count} 笔机器人撤单请求，继续查单确认终态。")
        for remote in client.pending(None):
            client_id = remote.get("clOrdId") or ""
            if self.owns_id("demo", client_id):
                local = self.store.find_order("demo", client_id, remote.get("ordId"))
                if not local or local["id"] != client_id or local["settled"]:
                    errors.append(UserError(f"发现无法与本地在途委托对应的 OKX 挂单 {client_id}，需要人工核对。"))
        balances = client.balances()
        midnight = boundary(self.clock(), DAY)
        books = self.store.demo_books(None, midnight)
        positions = []
        owned = {}
        for pair, book in sorted(books.items()):
            if book.qty > ZERO:
                base = pair.split("-")[0]
                owned[base] = owned.get(base, ZERO) + book.qty
                positions.append({"pair": pair, "base": base, "qty": wire(book.qty)})
        for base, qty in owned.items():
            if qty > balances.get(base, MISSING_BALANCE).cash:
                errors.append(UserError(f"OKX {base} 现货余额低于机器人台账，请核对成交、转账和手动卖出。"))
        pending = len(self.store.unsettled("demo"))
        report = state["emergency_report"]
        report.update(pending=pending, positions=positions, checked=self.clock())
        if state.get("pair") and not errors:
            instrument = client.instrument(state["pair"])
            book = self.sync_position(state, balances, instrument, midnight)
            state.update(position={"qty": wire(book.qty), "entry": wire(book.entry),
                                   "base": instrument.base, "quote": instrument.quote}, checked=self.clock())
        if errors:
            raise errors[0]
        if pending:
            state.update(status="waiting", message="正在撤销机器人委托并核对终态和逐笔成交。")
        else:
            report["complete"] = True
            state.update(status="stopped", message="紧急停止已生效，机器人委托已核对。")

    @staticmethod
    def remote_order_identity(order, remote):
        client_id = order["id"]
        if remote is None:
            raise UserError(f"委托 {client_id} 暂未查到。该交易对已暂停新委托，后台会继续查单。")
        remote_id = remote.get("ordId")
        if (not isinstance(remote_id, str) or not remote_id.isdigit()
                or (order["remote_id"] and remote_id != order["remote_id"])
                or remote.get("clOrdId") != client_id or remote.get("instId") != order["pair"]
                or remote.get("side") != order["side"]):
            raise UserError(f"委托 {client_id} 的归属或方向异常，已暂停新委托。")
        state = remote.get("state")
        if state not in (*OPEN_STATES, *TERMINAL_STATES[:-1]):
            raise UserError(f"委托 {client_id} 的状态无法识别，已暂停新委托。")
        return remote_id, state

    def sync_order(self, client, order, remote):
        client_id = order["id"]
        remote_id, state = self.remote_order_identity(order, remote)
        expected = decimal(remote.get("accFillSz"), "累计成交数量")
        requested = Decimal(json.loads(order["payload"])["sz"])
        if not ZERO <= expected <= requested or (state == "filled" and expected != requested):
            raise UserError(f"委托 {client_id} 的累计成交数量异常，已暂停新委托。")
        rows = []
        if expected > self.store.fill_size(client_id):
            for row in client.fills(order["pair"], remote_id):
                bill, fee_ccy = row.get("billId"), row.get("feeCcy", "")
                if (not isinstance(bill, str) or not bill.isdigit() or row.get("ordId") != remote_id
                        or row.get("instId") != order["pair"] or row.get("side") != order["side"]
                        or row.get("clOrdId") not in (client_id, "", None)):
                    raise UserError(f"委托 {client_id} 的逐笔成交归属异常，已暂停新委托。")
                fee = decimal(row.get("fee"), "手续费")
                if fee and not re.fullmatch(r"[A-Z0-9]{1,16}", str(fee_ccy)):
                    raise UserError(f"委托 {client_id} 的手续费币种异常，已暂停新委托。")
                rows.append({
                    "bill": bill, "ts": timestamp(row.get("fillTime") or row.get("ts"), "成交"),
                    "qty": wire(positive(row.get("fillSz"), "成交数量").normalize()),
                    "price": wire(positive(row.get("fillPx"), "成交价").normalize()),
                    "fee": wire(fee.normalize()), "fee_ccy": fee_ccy or "",
                })
        message = ""
        if state in ("canceled", "mmp_canceled"):
            message = "未成交部分已撤销。" if expected else "委托已撤销，无成交。"
        if not self.store.sync_fills(order, state, remote_id, rows, expected, self.clock(), message):
            raise UserError(f"委托 {client_id} 的逐笔成交尚未齐全，已暂停新委托，后台会继续核对。")
        return state

    def sync_local(self, client, order):
        return self.sync_order(client, order, client.order(order["pair"], order["id"]))

    def reconcile(self, mode, pair, client):
        waiting = {order["id"]: order for order in self.store.unsettled(mode, pair)}
        for remote in client.pending(pair):
            client_id = remote.get("clOrdId") or ""
            if self.owns_id(mode, client_id):
                local = waiting.get(client_id) or self.store.find_order(mode, client_id, remote.get("ordId"))
                if not local or local["pair"] != pair:
                    raise UserError(f"发现本实例未登记的 OKX 挂单 {client_id}，已暂停新委托。")
                waiting[client_id] = local
        if mode in self.needs_recovery:
            for fill in client.recent_fills(pair):
                client_id, remote_id = fill.get("clOrdId") or "", fill.get("ordId") or ""
                local = self.store.find_order(mode, client_id, remote_id)
                if not local and self.owns_id(mode, client_id):
                    raise UserError(f"发现本实例未登记的 OKX 成交 {client_id}，已暂停新委托。")
                if local and (local["pair"] != pair or not self.store.has_fill(local["id"], fill.get("billId"))):
                    waiting[local["id"]] = local
        for order in waiting.values():
            self.sync_local(client, order)
        return client.balances()

    def owns_id(self, mode, client_id):
        return isinstance(client_id, str) and client_id.startswith(self.prefix(mode))

    def sync_position(self, state, balances, instrument, midnight):
        books = self.store.books(state["mode"], instrument.base, midnight)
        actual = balances.get(instrument.base, MISSING_BALANCE)
        owned = sum((book.qty for book in books.values()), ZERO)
        if owned > actual.cash:
            raise UserError(f"OKX {instrument.base} 现货余额低于机器人台账，请核对成交、转账和手动卖出。")
        book = books.get(state["pair"], Book())
        if state["mode"] == "demo":
            state["position_check"] = {"robot_qty": wire(book.qty), "robot_total": wire(owned),
                                       "account_qty": wire(actual.cash), "base": instrument.base,
                                       "checked": self.clock()}
        return book

    def mark(self, pair, book, midnight, last):
        opening_value = ZERO
        if book.opening_qty:
            dates = self.market.recent(pair, "1D", 3)
            for candle, _confirmed in dates:
                if candle.ts == midnight:
                    opening_value = Decimal(str(candle.open)) * book.opening_qty
                    break
            else:
                raise UserError("缺少北京时间零点开盘价，已暂停开仓。")
        return book.day_cash + book.qty * last - opening_value

    def step(self, state, reconcile_only, deadline):
        mode, pair, bar = (state[key] for key in ("mode", "pair", "bar"))
        strategy = self.store.version(state["version"])["strategy"]
        client = self.client(state)
        balances = self.reconcile(mode, pair, client)
        instrument = client.instrument(pair)
        now = self.clock()
        midnight = boundary(now, DAY)
        book = self.sync_position(state, balances, instrument, midnight)
        self.needs_recovery.discard(mode)
        state.update(
            checked=now, minimum=wire(instrument.minimum), status="stopped" if state.get("stopped") else "ready",
            message="",
            position={"qty": wire(book.qty), "entry": wire(book.entry), "base": instrument.base, "quote": instrument.quote},
        )
        tradable = book.qty >= instrument.minimum
        if not tradable:
            if state.pop("exit_retry", None) and book.qty > ZERO:
                self.store.demo_risk_update(now, "exit_dust", f"剩余 {wire(book.qty)} {instrument.base}，低于最小委托量。")
            state["exit_latch"] = None
            state["exit_signal_ts"] = None
        if mode == "demo":
            state["position"]["below_minimum"] = ZERO < book.qty < instrument.minimum
        if self.store.unsettled(mode, pair):
            state.update(status="waiting", message="机器人委托仍有在途数量，等待终态后再处理新信号。")
            return
        if reconcile_only or state.get("stopped") or self.submission_suspended(mode):
            return
        step = BARS[bar][0]
        expected = boundary(now, step) - step
        retry = state.get("exit_retry") if mode == "demo" else None
        if retry:
            last = self.store.find_order(mode, retry["order_id"], "")
            if not last or not last["settled"] or last["state"] not in TERMINAL_STATES:
                raise UserError("退出委托终态无法确认，需先核对剩余仓位。")
            if retry["attempt"] >= DEMO_EXIT_RETRY_LIMIT or now >= retry["started"] + DEMO_EXIT_RETRY_WINDOW:
                raise UserError("已达到自动退出重试上限，请核对并处理剩余模拟仓位。")
            if now < last["updated"] + DEMO_EXIT_RETRY_DELAY:
                state.update(status="waiting", message="有剩余模拟仓位，等待退出委托重试间隔。")
                return
        elif state["cursor"] >= expected:
            return
        latch = state.get("exit_latch")
        # A fresh entry can only use the latest close. For an existing position,
        # recover any exit reached since its fills and the last evaluated close.
        first = expected
        if tradable and not latch:
            first = max(state["cursor"] + step, boundary(book.opened, step))
            if (expected - first) // step >= MAX_RECOVERY_BARS:
                raise UserError("待检查的历史 K 线过多，自动委托已拦截。请先在 OKX 核对并处理现有仓位。")
        signal_ts = expected + step
        if retry:
            signal = Signal("sell", retry["rules"])
            signal_ts = retry["signal_ts"]
        else:
            warmup = warmup_size(strategy)
            history_start = first - warmup * step
            candles = self.market.history(pair, bar, history_start, expected + step)
            if not candles or candles[-1].ts != expected:
                state.update(status="waiting", message="等待 OKX 确认最新 K 线收盘。")
                return
            if candles[0].ts != history_start:
                raise UserError("OKX K 线预热或中断期间数据不足。请核对仓位，等待完整数据后重试。")
            check_continuity(candles, step)
            if tradable and latch:
                signal = Signal("sell", latch)
                signal_ts = state.get("exit_signal_ts") or signal_ts
            else:
                signals = Signals(strategy, candles)
                signal = None
                entry = float(book.entry) if tradable else None
                for index in range(warmup, len(candles)):
                    signal = signals.at(index, entry)
                    if signal:
                        signal_ts = candles[index].ts + step
                        break
        if signal is None:
            state["cursor"] = expected
            return
        state["last_signal"] = {"ts": signal_ts, "side": signal.side, "rules": signal.rules, "note": ""}
        if signal.side == "sell":
            state["exit_latch"] = signal.rules
            state["exit_signal_ts"] = signal_ts
        if signal.side == "buy":
            if state["paused"]:
                self.skip_signal(state, expected, "已暂停开仓，本次买入信号已跳过。")
                return
            if self.clock() - (expected + step) > OPEN_WINDOW_MS:
                self.skip_signal(state, expected, "买入信号已超过收盘后 60 秒，等待下一个新信号。")
                return

        ticker = self.market.ticker(pair)
        if not -5_000 <= self.clock() - ticker.ts <= 12_000:
            raise UserError("OKX 盘口报价过期，请检查网络，等待新报价。")
        if (signal.side == "buy" and (
                boundary(self.clock(), step) - step != expected or boundary(self.clock(), DAY) != midnight)):
            self.skip_signal(state, expected, "行情周期已推进，本次买入信号已跳过。")
            return
        try:
            day_pnl = self.mark(pair, book, midnight, ticker.last)
            state["day_pnl"] = {"amount": wire(day_pnl), "day": midnight}
        except UserError:
            if signal.side == "buy":
                raise
            day_pnl = None
            state.pop("day_pnl", None)
        if signal.side == "buy":
            if mode == "demo":
                if self.store.demo_has_unsettled():
                    self.skip_signal(state, expected, "模拟盘还有委托待核对，已拦截开仓。")
                    return

                def mark_other(other, other_book):
                    quote = self.market.ticker(other) if other_book.qty else None
                    if quote and not -5_000 <= self.clock() - quote.ts <= 12_000:
                        raise UserError("其他模拟持仓的报价已过期，暂不能核算合计日内盈亏。")
                    return self.mark(other, other_book, midnight, quote.last if quote else ZERO)

                reason = self.demo_risk.evaluate_entry(state, instrument.quote, midnight, day_pnl, mark_other)
                if reason:
                    self.skip_signal(state, expected, reason)
                    return
            elif day_pnl <= -Decimal(state["limits"]["daily_loss"]):
                self.skip_signal(state, expected, "达到日内亏损上限，已拦截开仓。")
                return

        payload = self.order_payload(state, strategy, instrument, balances, book, ticker, signal.side)
        if payload is None:
            if retry:
                raise UserError("剩余模拟仓位无法按当前限额和余额卖出，请核对。")
            self.skip_signal(state, expected, "可用资金、风险限额或可卖仓位低于 OKX 最小下单量。")
            return
        if mode == "demo":
            reason = demo_order_allowed(state, payload, book, ticker)
            if reason:
                self.store.demo_risk_update(self.clock(), "limit", reason)
                self.skip_signal(state, expected, reason)
                return
        sent_at = self.clock()
        if signal.side == "buy" and sent_at - (expected + step) > OPEN_WINDOW_MS:
            self.skip_signal(state, expected, "验价后信号已超过收盘后 60 秒，本次买入已跳过。")
            return
        if sent_at - ticker.ts > 12_000 or boundary(sent_at, step) - step != expected:
            raise UserError("验价期间盘口或 K 线已更新，等待重新计算委托。")
        if time.monotonic() > deadline:
            raise UserError("本轮检查耗时过长，已拦截委托，等待新一轮行情和对账。")
        if retry and sent_at >= retry["started"] + DEMO_EXIT_RETRY_WINDOW:
            raise UserError("已达到自动退出重试时限，请核对剩余模拟仓位。")
        matched = self.submit(state, client, signal, expected, payload)
        if mode == "demo" and matched in TERMINAL_STATES:
            fresh = client.balances()
            book = self.sync_position(state, fresh, instrument, boundary(self.clock(), DAY))
            state["position"].update(qty=wire(book.qty), entry=wire(book.entry))
            state["position"]["below_minimum"] = ZERO < book.qty < instrument.minimum
            state["checked"] = state["position_check"]["checked"]

    def submission_suspended(self, mode):
        if mode == "demo" and self.demo_risk.halted.is_set():
            return True
        with self.control_lock:
            return self.stop_event.is_set() or bool(self.suspending[mode])

    @staticmethod
    def skip_signal(state, candle, note):
        state["cursor"] = candle
        state["last_signal"]["note"] = note

    def order_payload(self, state, strategy, instrument, balances, book, ticker, side):
        buy_max, sell_min = self.market.price_limits(state["pair"])
        max_order = Decimal(state["limits"]["max_order"])
        quote_wallet = balances.get(instrument.quote, MISSING_BALANCE)
        if instrument.max_usd > ZERO:
            usd = quote_wallet.usd if quote_wallet.usd > ZERO else self.market.usd_price(instrument.quote)
            max_order = min(max_order, instrument.max_usd / usd)
        if side == "buy":
            price = ticker.ask * (1 + PRICE_BUFFER)
            if buy_max is not None:
                price = min(buy_max, price)
            price = quantum(price, instrument.tick)
            if price < ticker.ask:
                raise UserError("OKX 最高买价低于卖一价，等待盘口恢复。")
            position_room = Decimal(state["limits"]["max_position"]) - book.qty * max(ticker.last, price)
            budget = buy_budget(quote_wallet.available, Decimal(str(strategy["size_pct"])), max_order, position_room)
            size = budget / price
        else:
            price = ticker.bid * (1 - PRICE_BUFFER)
            if sell_min is not None:
                price = max(sell_min, price)
            price = quantum(price, instrument.tick, ROUND_CEILING)
            if price > ticker.bid:
                raise UserError("OKX 最低卖价高于买一价，等待盘口恢复。")
            available = balances.get(instrument.base, MISSING_BALANCE).available
            size = min(available, book.qty, max_order / max(ticker.bid, price))
        if instrument.max_size > ZERO:
            size = min(size, instrument.max_size)
        size = quantum(size, instrument.lot)
        if size < instrument.minimum:
            return None
        result = {
            "instId": state["pair"], "tdMode": "cash", "side": side, "ordType": "ioc",
            "px": wire(price), "sz": wire(size), "stpMode": "cancel_taker",
        }
        if instrument.quote_param:
            result["tradeQuoteCcy"] = instrument.quote_param
        return result

    def submit(self, state, client, signal, candle, payload):
        mode = state["mode"]
        if self.submission_suspended(mode):
            return
        prefix = self.prefix(mode)
        exit_order = mode == "demo" and signal.side == "sell"
        previous = state.get("exit_retry") if exit_order else None
        bar = previous["bar"] if previous else state["bar"]
        order_candle = previous["candle"] if previous else candle
        attempt = previous["attempt"] + 1 if previous else 0
        identity = f"{state['pair']}:{bar}:{order_candle}"
        if attempt:
            identity += f":{attempt}"
        suffix = hashlib.sha256(identity.encode()).hexdigest()[:20]
        client_id = prefix + suffix
        payload.update(clOrdId=client_id, tag=prefix)
        intent_state = state
        if exit_order:
            # Keep the in-memory cursor and retry pointer aligned with the SQLite transaction.
            intent_state = dict(state, last_signal=dict(state["last_signal"]))
        self.skip_signal(intent_state, candle, "委托已登记，等待 OKX 回执。")
        now = self.clock()
        expires_at = now + ORDER_TTL_MS
        stored_payload = dict(payload, expires_at=expires_at, signal_ts=state["last_signal"]["ts"])
        if attempt:
            stored_payload.update(exit_attempt=attempt, exit_bar=bar)
        if exit_order:
            intent_state["exit_retry"] = {"order_id": client_id, "bar": bar, "candle": order_candle,
                                          "attempt": attempt, "started": previous["started"] if previous else now,
                                          "rules": signal.rules, "signal_ts": state["last_signal"]["ts"]}
        if not self.store.intent(intent_state, client_id, order_candle, signal.side, stored_payload,
                                 signal.rules, now):
            if previous:
                raise UserError("退出重试登记冲突，请核对模拟委托。")
            self.skip_signal(state, candle, "同一根 K 线已有机器人委托。")
            return
        if exit_order:
            state.update(intent_state)
        if self.submission_suspended(mode):
            note = "暂停或停止期间取消发送，委托未提交至 OKX。"
            self.store.update_order(client_id, "not_sent", self.clock(), note, settled=True)
            state["last_signal"]["note"] = note
            return
        try:
            remote_id = client.place(payload, expires_at=expires_at)
            self.store.update_order(client_id, "accepted", self.clock(), remote_id=remote_id)
        except ApiError as exc:
            if exc.code in DEFINITE_REJECTIONS:
                self.store.update_order(client_id, "rejected", self.clock(), str(exc), settled=True)
                state["last_signal"]["note"] = str(exc)
                return
            self.store.update_order(client_id, "unknown", self.clock(), str(exc))
        order = self.store.find_order(state["mode"], client_id, "")
        if mode == "demo":
            remote = None if self.demo_risk.halted.is_set() else client.order(order["pair"], client_id)
            if self.demo_risk.halted.is_set():
                state["last_signal"]["note"] = "急停已生效，后台将撤销并核对该委托。"
                return
            matched = self.sync_order(client, order, remote)
        else:
            matched = self.sync_local(client, order)
        if matched in OPEN_STATES:
            state.update(status="waiting", message="委托已找到，正在等待终态。")
        state["last_signal"]["note"] = "委托已从 OKX 查单确认，详情见委托和成交。"
        if state["last_signal"]["ts"] < candle + BARS[state["bar"]][0]:
            state["last_signal"]["note"] = "已按当前报价处理此前的退出信号。" + state["last_signal"]["note"]
        return matched

    def cancel_demo_orders(self, client, orders, recover_missing=False):
        count = 0
        errors = []
        for order in orders:
            pair, client_id = order["pair"], order["id"]
            try:
                if not self.owns_id("demo", client_id):
                    raise UserError(f"委托 {client_id} 的归属无法确认，已等待人工核对。")
                remote = client.order(pair, client_id)
                if remote is None and recover_missing and order["state"] in ("submitting", "unknown"):
                    remote = self.find_order_for_recovery(client, order)
                    if remote is None:
                        self.store.update_order(client_id, "no_record", self.clock(),
                                                "已核对 OKX 挂单、历史委托和成交，查无该笔委托。", settled=True)
                        continue
                _, actual = self.remote_order_identity(order, remote)
                if actual in OPEN_STATES:
                    try:
                        client.cancel(pair, client_id)
                        count += 1
                    except UserError:
                        if self.sync_local(client, order) in OPEN_STATES:
                            raise
                        continue
                    remote = client.order(pair, client_id)
                self.sync_order(client, order, remote)
            except UserError as exc:
                errors.append(exc)
        return count, errors

    def cancel(self, mode):
        self.mode(mode)
        with self.locks[mode]:
            state = self.store.runner(mode)
            if not state.get("version"):
                raise UserError("当前没有已启动的策略或机器人挂单。")
            client = self.client(state)
            orders = self.store.unsettled(mode, state["pair"])
            if mode == "demo":
                count, errors = self.cancel_demo_orders(client, orders)
            else:
                count = 0
                errors = []
                for order in orders:
                    try:
                        actual = self.sync_local(client, order)
                        if actual in OPEN_STATES:
                            try:
                                client.cancel(order["pair"], order["id"])
                                count += 1
                            finally:
                                self.sync_local(client, order)
                    except UserError as exc:
                        errors.append(exc)
            error = str(errors[0]) if errors else None
            if errors:
                state.update(status="blocked", message=error)
                self.store.update_runner(state)
                self.needs_recovery.add(mode)
            return {"requested": count, "error": error, "status": self.status(mode)}
