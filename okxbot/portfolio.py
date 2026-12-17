"""Isolated USDT paper books. All money crosses the JSON boundary as decimal strings."""

import json
from decimal import Decimal as D
from decimal import InvalidOperation
from uuid import uuid4

from .strategy import UserError, spot_pair


def require(condition, message):
    if not condition:
        raise UserError(message)


def amount(value, low=0, high=10**15):
    try:
        x = D(str(value))
    except InvalidOperation:
        raise UserError("金额或比例格式有误。") from None
    require(x.is_finite() and low <= x <= high and x.as_tuple().exponent >= -24, "金额或比例超出范围。")
    return x


def create(store, raw):
    total = amount(raw.get("total"), 1)
    parts = raw.get("parts")
    require(isinstance(parts, list) and 1 <= len(parts) <= 20, "请选择 1 至 20 个策略。")
    members = {}
    reserve = total
    for i, part in enumerate(parts):
        require(isinstance(part, dict), "策略配置格式错误。")
        version = store.version(part.get("version"))
        s = version["strategy"]
        require(
            s.get("market") in (None, "spot") and spot_pair(s["pair"]).endswith("-USDT"),
            "仅支持普通 USDT 现货策略。",
        )
        budget = total * amount(part.get("weight"), D(".0001"), 100) / 100
        reserve -= budget
        members[str(i)] = {
            "strategy": s,
            "version": version["id"],
            "budget": str(budget),
            "cash": str(budget),
            "qty": "0",
            "cost": "0",
            "status": "停止",
            "loss": str(amount(part.get("loss", budget))),
            "single": str(amount(part.get("single", budget))),
        }
    require(reserve >= 0, "资金分配超过 100%。")
    return {
        "name": str(raw.get("name") or "现货组合")[:60],
        "total": str(total),
        "reserve": str(reserve),
        "members": members,
        "orders": {},
        "bills": {},
        "events": [],
        "emergency": False,
        "loss": str(amount(raw.get("loss", total))),
        "exposure": str(amount(raw.get("exposure", total))),
        "pair_limit": str(amount(raw.get("pair_limit", total))),
        "drawdown": str(amount(raw.get("drawdown", 100), 0, 100)),
    }


def frozen(book, key, side):
    return sum(
        (D(o["hold"]) for o in book["orders"].values() if o["owner"] == key and o["side"] == side), D(0)
    )


def audit(book, marks):
    cash = D(book["reserve"])
    values = {}
    for key, m in book["members"].items():
        qty, money = D(m["qty"]), D(m["cash"])
        require(qty >= frozen(book, key, "sell") and money >= frozen(book, key, "buy"), "账本冻结量异常。")
        pair = m["strategy"]["pair"]
        require(not qty or pair in marks and amount(marks[pair]) > 0, "缺少持仓估值。")
        values[key] = money + qty * D(str(marks.get(pair, 0)))
        cash += money
    return cash, sum(values.values(), D(book["reserve"])), values


def register(book, key, signal, side, qty, limit, fee=0):
    m = book["members"][key]
    qty, limit, fee = amount(qty), amount(limit), amount(fee, 0, 1)
    require(side in ("buy", "sell") and qty > 0 and limit > 0, "委托数量或价格无效。")
    oid = f"{key}/{side}/{signal}"
    require(oid not in book["orders"], "重复委托。")
    buy = side == "buy"
    hold = qty * limit * (1 + fee) if buy else qty
    require(hold <= D(m["cash" if buy else "qty"]) - frozen(book, key, side), "所属可用资金或持仓不足。")
    book["orders"][oid] = {
        "owner": key,
        "side": side,
        "qty": str(qty),
        "price": str(limit),
        "hold": str(hold),
        "filled": "0",
        "state": "待核对",
        "fee_rate": str(fee),
    }
    return oid


def fill(book, oid, bill, qty, price, fee=0, base=False):
    o = book["orders"][oid]
    m = book["members"][o["owner"]]
    qty, price, fee = amount(qty), amount(price), amount(fee)
    data = {"order": oid, "qty": str(qty), "price": str(price), "fee": str(fee), "base": base}
    if bill in book["bills"]:
        require(book["bills"][bill] == data, "成交流水冲突。")
        return
    buy = o["side"] == "buy"
    left = D(o["qty"]) - D(o["filled"]) - qty
    require(o["state"] == "待核对" and left >= 0 and qty and price, "成交数量或终态异常。")
    require(price <= D(o["price"]) if buy else price >= D(o["price"]), "成交超过保护价。")
    delta = qty * (1 if buy else -1) - (fee if base else 0)
    change = qty * price * (-1 if buy else 1) - (0 if base else fee)
    units, money = D(m["qty"]) + delta, D(m["cash"]) + change
    hold = left * D(o["price"]) * (1 + D(o["fee_rate"])) if buy else left
    require(units >= 0 and money >= 0 and (not buy or delta > 0), "手续费或成交导致超支。")
    require(
        money >= frozen(book, o["owner"], "buy") + (hold - D(o["hold"]) if buy else 0)
        and units >= frozen(book, o["owner"], "sell") + (0 if buy else hold - D(o["hold"])),
        "侵占冻结资产。",
    )
    cost = D(m["cost"]) - change if buy else D(m["cost"]) * units / D(m["qty"])
    m.update(qty=str(units), cash=str(money), cost=str(cost))
    o.update(hold=str(hold), filled=str(D(o["qty"]) - left))
    book["bills"][bill] = data


def terminal(book, oid, actual):
    o = book["orders"][oid]
    require(D(o["filled"]) == amount(actual), "等待成交明细，继续冻结。")
    o.update(state="全部成交" if D(o["qty"]) == D(o["filled"]) else "撤余", hold="0")


class Repository:
    def __init__(self, store):
        self.store = store
        with store.db(True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS portfolio(id TEXT PRIMARY KEY, body TEXT NOT NULL)")

    def add(self, book):
        uid = uuid4().hex
        with self.store.db(True) as db:
            db.execute("INSERT INTO portfolio VALUES (?,?)", (uid, json.dumps(book)))
        return uid

    def change(self, uid, action):
        with self.store.db(True) as db:
            row = db.execute("SELECT body FROM portfolio WHERE id=?", (uid,)).fetchone()
            require(row, "找不到组合。")
            book = json.loads(row[0])
            result = action(book)
            db.execute("UPDATE portfolio SET body=? WHERE id=?", (json.dumps(book), uid))
            return result


def risk(book, marks, ts):
    """Latch limits until the next Shanghai day. Drawdown stays locked."""
    cash, equity, values = audit(book, marks)
    day = (ts + 28800000) // 86400000
    for account, value in [(book, equity)] + [(book["members"][k], v) for k, v in values.items()]:
        if account.get("day") != day:
            account.update(day=day, opening=account.get("last", str(value)), locked=False)
        account["last"] = str(value)
        if D(account["opening"]) - value >= D(account["loss"]):
            account["locked"] = True
    high = max(equity, D(book.get("high", book["total"])))
    book["high"] = str(high)
    if (high - equity) * 100 >= high * D(book["drawdown"]):
        book["draw_locked"] = True
    return cash, equity, values


def approve(book, key, signal, side, qty, limit, fee, marks, ts):
    m = book["members"][key]
    pair = m["strategy"]["pair"]
    require(
        not book["emergency"] and not book.get("fault") and m["status"] == "运行", "已停止或账本待核实。"
    )
    require(pair not in book.get("blocked", []) and amount(marks.get(pair)) > 0, "品种行情异常。")
    require(
        not any(o["owner"] == key and o["state"] == "待核对" for o in book["orders"].values()),
        "请先核对在途委托。",
    )
    if side == "buy":
        risk(book, marks, ts)
        require(not (book.get("draw_locked") or book["locked"] or m["locked"]), "已触发亏损限制。")
        need = amount(qty) * amount(limit) * (1 + amount(fee))
        require(need <= D(m["single"]), "超过单笔限制。")
        total = same = D(0)
        for k, other in book["members"].items():
            symbol = other["strategy"]["pair"]
            used = D(other["qty"]) * D(str(marks.get(symbol, 0))) + frozen(book, k, "buy")
            total += used
            if symbol == pair:
                same += used
        require(
            total + need <= D(book["exposure"]) and same + need <= D(book["pair_limit"]),
            "超过组合或品种上限。",
        )
        require(need + D(m["cost"]) <= D(m["budget"]), "超过固定预算。")
    return register(book, key, signal, side, qty, limit, fee)


def reserve_order(repo, uid, *args):
    def operation(book):
        try:
            return approve(book, *args), None
        except UserError as err:
            return None, str(err)

    oid, error = repo.change(uid, operation)
    require(oid, error)
    return oid


def reconcile_assets(book, balances=None):
    """Rebuild ownership from executions, never attribute a wallet surplus."""
    from collections import defaultdict

    positions = {k: [D(m["budget"]), D(0)] for k, m in book["members"].items()}
    totals = defaultdict(D)
    totals["USDT"] = D(book["reserve"])
    sizes = defaultdict(D)
    require(sum(v[0] for v in positions.values()) + totals["USDT"] == D(book["total"]), "预算不守恒。")
    for row in book["bills"].values():
        oid = row["order"]
        require(oid in book["orders"], "成交归属缺失。")
        o = book["orders"][oid]
        require(o["owner"] in positions, "策略归属缺失。")
        cash, qty = positions[o["owner"]]
        size = amount(row["qty"])
        signed = size if o["side"] == "buy" else -size
        fee = amount(row["fee"])
        cash -= signed * amount(row["price"]) + (0 if row["base"] else fee)
        qty += signed - (fee if row["base"] else 0)
        require(cash >= 0 and qty >= 0, "成交导致资产透支。")
        positions[o["owner"]] = [cash, qty]
        sizes[oid] += size
    for oid, o in book["orders"].items():
        left = amount(o["qty"]) - sizes[oid]
        require(sizes[oid] == amount(o["filled"]) and left >= 0, "成交明细不一致。")
        hold = left if o["side"] == "sell" else left * amount(o["price"]) * (1 + amount(o["fee_rate"]))
        require(amount(o["hold"]) == (hold if o["state"] == "待核对" else 0), "冻结金额不一致。")
    for k, (cash, qty) in positions.items():
        m = book["members"][k]
        require(cash == amount(m["cash"]) and qty == amount(m["qty"]), "持仓或资金账差。")
        totals["USDT"] += cash
        totals[m["strategy"]["pair"].split("-")[0]] += qty
    if balances is not None:
        for currency, value in totals.items():
            require(amount(balances.get(currency, 0)) >= value, "账户余额无法覆盖组合资产。")
    return dict(totals)
