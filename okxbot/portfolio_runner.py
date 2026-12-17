"""Finite virtual sessions. No credentials or network order route."""

from decimal import Decimal as D
from uuid import uuid4

from .portfolio import amount, approve, fill, reconcile_assets, require, terminal
from .strategy import UserError


def control(book, key, status):
    require(key == "*" or key in book["members"], "策略不存在。")
    require(status in ("运行", "暂停", "停止", "急停"), "未知控制操作。")
    if status == "急停":
        require(key == "*", "急停适用于整个组合。")
        book["emergency"] = True
        status = "停止"
    if status == "运行":
        require(not book["emergency"] and not book.get("fault"), "当前组合已锁定。")
        require(all(o["state"] != "待核对" for o in book["orders"].values()), "重启后先核对在途委托。")
    for k, m in book["members"].items():
        if key in (k, "*"):
            m["status"] = status
            if status != "运行":
                m.pop("exit", None)


def schedule(book, oid, ts):
    o = book["orders"][oid]
    m = book["members"][o["owner"]]
    if o["side"] != "sell" or m["status"] != "运行" or book["emergency"]:
        return
    require(o["state"] != "待核对", "等待终态。")
    left = D(o["qty"]) - D(o["filled"])
    prev = m.pop("exit", {})
    if left:
        m["exit"] = {
            "left": str(left),
            "after": ts + 10000,
            "end": prev.get("end", ts + 300000),
            "attempt": prev.get("attempt", 0) + 1,
            "parent": oid,
        }


def remainder(m, ts, lot, minimum):
    retry = m["exit"]
    require(retry["attempt"] <= 3 and ts <= retry["end"], "补卖已达上限，请检查余仓。")
    require(ts >= retry["after"], "等待补卖间隔。")
    qty = min(D(m["qty"]), D(retry["left"])) // lot * lot
    require(qty >= minimum and qty > 0, "余仓低于最小数量。")
    return qty


class VirtualRunner:
    """Submit once after durable reservation. The injected exchange is offline only."""

    def __init__(self, repo, uid, exchange):
        require(getattr(exchange, "virtual", False) is True, "仅限虚拟交易所。")
        self.repo, self.uid, self.exchange = repo, uid, exchange

    def send(self, k, signal, side, qty, limit, marks, ts, lot="1", minimum="1"):
        def prepare(b):
            require(not b.get("fault") and not b["emergency"], "组合已停止。")
            reconcile_assets(b, self.exchange.balances() if hasattr(self.exchange, "balances") else None)
            m = b["members"][k]
            size = qty
            token = signal
            if m.get("exit"):
                require(side == "sell", "待补卖。")
                size = remainder(m, ts, D(lot), D(minimum))
                token = m["exit"]["parent"] + "r"
            oid = approve(b, k, token, side, size, limit, 0, marks, ts)
            o = b["orders"][oid]
            o.update(client=uuid4().hex, ts=ts, pair=m["strategy"]["pair"])
            return oid

        oid = self.repo.change(self.uid, prepare)

        def submit(b):
            o = b["orders"][oid]
            if b["emergency"] or b["members"][k]["status"] != "运行" or b.get("fault"):
                terminal(b, oid, 0)
                return
            try:
                self.exchange.submit(dict(o))
            except OSError:
                b["events"].append({"ts": ts, "key": k, "reason": "回执未知，等待查单"})

        self.repo.change(self.uid, submit)
        return oid

    def reconcile(self, ts):
        def sync(b):
            for oid, o in b["orders"].items():
                if o["state"] != "待核对":
                    continue
                remote = self.exchange.query(o["client"])
                if not remote:
                    continue
                require(all(remote.get(f) == o[f] for f in ("client", "pair", "side", "qty")), "归属异常。")
                if b["emergency"] and not remote["done"] and not o.get("cancel_sent"):
                    self.exchange.cancel(o["client"])
                    o["cancel_sent"] = True
                for row in remote["fills"]:
                    fill(b, oid, **row)
                require(D(o["filled"]) <= amount(remote["actual"]) <= D(o["qty"]), "远端成交累计量异常。")
                if remote["done"] and amount(remote["actual"]) == D(o["filled"]):
                    terminal(b, oid, remote["actual"])
                    schedule(b, oid, ts)
            reconcile_assets(b, self.exchange.balances() if hasattr(self.exchange, "balances") else None)

        try:
            self.repo.change(self.uid, sync)
        except UserError:
            self.repo.change(self.uid, lambda b: b.update(fault=True))
            raise


def advance(snap, book, expected, steps):
    from .portfolio_replay import Replay

    require(not book["emergency"] and not book.get("fault"), "组合已锁定。")
    require(any(m["status"] == "运行" for m in book["members"].values()), "请先启动策略。")
    cursor = book.get("cursor", 0)
    require(expected == cursor, "进度已变化，请刷新。")
    require(isinstance(steps, int) and 1 <= steps <= 100, "单次推进 1 至 100 个时点。")
    reconcile_assets(book)
    replay = Replay(snap, book=book)
    require(cursor < len(replay.timeline) - 1, "模拟已结束。")
    for ts in replay.timeline[cursor : min(cursor + steps, len(replay.timeline) - 1)]:
        replay.step(ts)
        cursor += 1
    replay.close(replay.timeline[cursor])
    reconcile_assets(book)
    book["cursor"] = cursor
    if cursor == len(replay.timeline) - 1:
        control(book, "*", "停止")
        book["finished"] = True
