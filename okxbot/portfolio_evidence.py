"""Offline evidence checks for an isolated spot session. No transport or order submission."""

from collections import defaultdict
from decimal import Decimal as D

from .portfolio import amount, reconcile_assets, require


def verify_session(book, history, fills, before, after):
    """Inputs must cover the whole isolated instrument window, including unexpected orders."""
    reconcile_assets(book)
    orders = {}
    for oid, order in book["orders"].items():
        if order["state"] == "未发送":
            require(order.get("reason") and not order.get("remote") and not D(order["filled"]), "未发送证据冲突。")
        else:
            orders[oid] = order
    require(book["orders"], "缺少本地委托记录。")
    clients = {o["client"]: oid for oid, o in orders.items()}
    require(len(clients) == len(orders) == len(history), "委托总数或编号异常。")
    remotes = {}
    seen = set()
    for row in history:
        client = row["clOrdId"]
        rid = row["ordId"]
        require(client in clients and client not in seen and rid and rid not in remotes, "未知或重复委托。")
        seen.add(client)
        oid = clients[client]
        o = orders[oid]
        remotes[rid] = oid
        require(
            row["instId"] == o["pair"] == book["members"][o["owner"]]["strategy"]["pair"]
            and row["side"] == o["side"]
            and row["tdMode"] == "cash"
            and row["ordType"] == "ioc"
            and amount(row["sz"]) == D(o["qty"])
            and amount(row["px"]) == D(o["price"])
            and amount(row["accFillSz"]) == D(o["filled"])
            and (row["state"], o["state"]) in (("filled", "全部成交"), ("canceled", "撤余")),
            "委托方向、金额或终态不一致。",
        )
    deltas = defaultdict(D)
    bills = set()
    for row in fills:
        bill = row["billId"]
        require(bill and bill not in bills and bill in book["bills"], "未知或重复成交。")
        bills.add(bill)
        local = book["bills"][bill]
        o = orders[local["order"]]
        base, quote = o["pair"].split("-")
        size, px, fee = amount(row["fillSz"]), amount(row["fillPx"]), D(row["fee"])
        require(
            remotes.get(row["ordId"]) == local["order"]
            and row["instId"] == o["pair"]
            and row["side"] == o["side"]
            and row.get("clOrdId") in (None, "", o["client"])
            and size == D(local["qty"])
            and px == D(local["price"])
            and fee == -D(local["fee"])
            and row["feeCcy"] == (base if local["base"] else quote),
            "成交或手续费不一致。",
        )
        signed = size if o["side"] == "buy" else -size
        deltas[base] += signed
        deltas[quote] -= signed * px
        deltas[row["feeCcy"]] += fee
    require(bills == set(book["bills"]), "缺少成交。")
    require(set(before) == set(after) and set(deltas) <= set(before), "缺少余额。")
    for ccy in before:
        require(amount(after[ccy]) - amount(before[ccy]) == deltas[ccy], "余额增减不一致，请复核账户账单。")
    return {"orders": len(seen), "fills": len(bills), "changes": {k: str(v) for k, v in deltas.items()}}


def verify_postings(book, history, fills, balances, postings):
    """Account bills are exact. Only compare balance display rounding after checking every posting."""
    expected = {}
    for f in fills:
        signed = amount(f["fillSz"]) * (1 if f["side"] == "buy" else -1)
        for ccy, change in (("XTZ", signed), ("USDT", -signed * amount(f["fillPx"]))):
            charged = f["feeCcy"] == ccy
            fee = D(f["fee"]) if charged else D(0)
            key = (f["ordId"], ccy, change + fee, fee, f["billId"] if charged else None)
            expected[key] = expected.get(key, 0) + 1
    before = {c: D(v) for c, v in book["baseline"].items()}
    after = before.copy()
    seen = set()
    for ccy, opening in list(before.items()):
        rows = sorted(postings[ccy], key=lambda x: (int(x["ts"]), int(x["billId"])))
        for i, row in enumerate(rows):
            bill = row["billId"]
            require(
                row["ccy"] == ccy and row["instId"] == "XTZ-USDT" and bill not in seen, "账单归属异常。"
            )
            seen.add(bill)
            delta, fee = D(row["balChg"]), D(row["fee"])
            key = (row["ordId"], ccy, delta, fee, bill)
            if not expected.get(key):
                key = (*key[:-1], None)
            require(expected.get(key, 0) > 0, "账单费用或金额不匹配。")
            expected[key] -= 1
            if i == 0:
                before[ccy] = after[ccy] = D(row["bal"]) - delta
            after[ccy] += delta
            require(after[ccy] == D(row["bal"]), "余额链不连续。")
        tolerance = D("1e-9") if ccy == "USDT" and rows else D(0)
        require(
            abs(before[ccy] - opening) <= tolerance and abs(after[ccy] - balances[ccy]) <= tolerance,
            "余额接口与账单差异过大。",
        )
    require(not any(expected.values()), "账单不完整。")
    result = verify_session(book, history, fills, before, after)
    return dict(result, postings=len(seen), display_delta={c: str(balances[c] - after[c]) for c in after})
