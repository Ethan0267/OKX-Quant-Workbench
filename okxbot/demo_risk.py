"""Risk controls and alerts scoped to the OKX spot demo runner."""

from decimal import Decimal
from threading import Event, Lock

from .okx import ZERO, wire
from .strategy import UserError


class DemoRisk:
    def __init__(self, store, clock):
        self.store = store
        self.clock = clock
        self.lock = Lock()
        self.halted = Event()
        self.requested = store.demo_flag("emergency")
        self.generation = 0
        if self.requested is not None:
            self.halted.set()

    def stop(self):
        with self.lock:
            if not self.halted.is_set():
                self.requested = self.clock()
                self.halted.set()
            self.generation += 1
            self.store.demo_risk_update(self.clock(), "emergency",
                                        "紧急停止已登记。后台将撤销本机器人挂单，并继续核对成交和持仓。",
                                        "emergency", self.requested)
            return self.snapshot()

    def clear(self, generation):
        with self.lock:
            if generation != self.generation:
                raise UserError("对账期间收到新的紧急停止指令，请重新核对。")
            self.store.demo_risk_update(self.clock(), "resumed",
                                        "紧急停止已解除。自动交易仍处于停止状态。",
                                        "emergency", None)
            self.requested = None
            self.halted.clear()

    def snapshot(self):
        return {"active": self.halted.is_set(), "requested": self.requested}

    def evaluate_entry(self, state, quote, midnight, active_pnl, mark_other):
        pair = state["pair"]
        loss_limit = Decimal(state["limits"]["daily_loss"])
        total = active_pnl
        prior = self.store.demo_flag(f"daily_loss:{quote}")
        for other, book in self.store.demo_books(quote, midnight).items():
            if other != pair:
                total += mark_other(other, book)
        breached = total <= -loss_limit
        latched = prior == midnight or breached
        state["account_risk"] = {"pnl": wire(total), "quote": quote, "day": midnight,
                                 "limit": wire(loss_limit), "latched": latched, "checked": self.clock()}
        if breached and prior != midnight:
            self.store.demo_risk_update(self.clock(), "daily_loss",
                                        f"模拟盘 {quote} 合计日内盈亏 {wire(total)}，达到亏损上限 {wire(loss_limit)}。",
                                        f"daily_loss:{quote}", midnight)
        if latched:
            return f"达到日内亏损上限，{quote} 计价的模拟盘开仓已拦截至北京时间次日。"
        return None

    def observe(self, state, previous, error_kind=None):
        status = state["status"]
        issue = None
        if status == "blocked":
            issue = {"kind": error_kind or "blocked", "message": state["message"]}
        elif status == "waiting" and "委托" in state["message"]:
            issue = {"kind": "waiting", "message": state["message"]}
        if issue != previous:
            if issue:
                self.store.demo_risk_update(self.clock(), issue["kind"], issue["message"])
            elif previous:
                self.store.demo_risk_update(self.clock(), "recovered", "本轮对账通过，上一项异常已解除。")
        state["demo_issue"] = issue


def demo_order_allowed(state, payload, book, ticker):
    """Independent last check of the proposed demo order, also on reductions."""
    quantity, price = Decimal(payload["sz"]), Decimal(payload["px"])
    limits = state["limits"]
    amount = quantity * (max(price, ticker.bid) if payload["side"] == "sell" else price)
    if quantity <= ZERO or price <= ZERO or amount > Decimal(limits["max_order"]):
        return "模拟风控拦截了价格、数量或单笔金额超限的委托。"
    if payload["side"] == "buy":
        if (book.qty + quantity) * max(price, ticker.last) > Decimal(limits["max_position"]):
            return "模拟风控拦截了超出仓位限额的开仓委托。"
    elif quantity > book.qty:
        return "模拟风控拦截了超出机器人持仓的卖出委托。"
    return None
