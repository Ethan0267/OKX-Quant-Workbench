"""Local portfolio UI. Snapshot IDs pin both decisions and their evidence."""

import hashlib
import json
import re
from copy import deepcopy

from .portfolio import Repository, create, reconcile_assets, require
from .portfolio_replay import Replay, capture, compare, validate_windows
from .portfolio_runner import advance, control
from .portfolio_stats import metrics


def digest(doc):
    evidence = {k: doc.get(k) for k in ("kind", "snap", "book", "solo")}
    return hashlib.sha256(json.dumps(evidence, sort_keys=True, allow_nan=False).encode()).hexdigest()


def verify_report(doc):
    if "digest" in doc:
        require(digest(doc) == doc["digest"], "报告完整性异常，复算前已阻止使用。")
    if doc["kind"] == "模拟":
        require("digest" in doc, "旧模拟缺少操作验证摘要，请从原回测重新演练后复盘。")
        return
    require(doc["kind"] == "回测" and Replay(doc["snap"]).run() == doc["book"]
            and compare(doc["snap"]) == doc["solo"], "快照复算结果不一致。")


def review(research, doc, raw):
    question = str(raw.get("question", "")).strip()
    require(0 < len(question) <= 500, "请填写复盘问题。")
    book = doc["book"]
    verify_report(doc)
    reconcile_assets(book)
    exclude = raw.get("exclude")
    if exclude:
        require(exclude in book["members"] and doc["kind"] == "回测", "请选择回测中的策略。")
        book = Replay(doc["snap"], [k for k in book["members"] if k != exclude]).run()
    require(
        not re.search("假如|如果|假设|去掉|调整|移除|剔除|换成", question) or exclude,
        "假设分析请先选择剔除的策略。其他参数请另建组合重算。",
    )
    stats = metrics(book)
    facts = {
        key: {"label": label, "value": stats[key], "unit": unit}
        for key, label, unit in [
            ("net", "收益率", "%"),
            ("drawdown", "最大回撤", "%"),
            ("fees", "折算手续费", " USDT"),
            ("slip", "滑点成本", " USDT"),
            ("final", "期末权益", " USDT"),
        ]
    }
    for k, v in stats["parts"].items():
        facts["pnl_" + chr(97 + int(k))] = {
            "label": f"策略 {int(k) + 1} 净损益",
            "value": v["pnl"],
            "unit": " USDT",
        }
    oid = raw.get("order")
    if oid and oid in book["orders"]:
        o = book["orders"][oid]
        facts["filled"] = {"label": f"委托 {oid} 成交量", "value": o["filled"], "unit": ""}
        facts["price"] = {"label": "委托限价", "value": o["price"], "unit": " USDT"}
    keys = list(facts)
    mode = raw.get("provider", "local")
    if mode != "local":
        plan = research.model_plan(
            mode,
            {"report_facts": facts},
            [{"role": "user", "content": question + "。只选择能回答问题的字段，用方括号引用。"}],
        )
        reply = plan.get("reply")
        require(
            plan.get("action") == "answer" and isinstance(reply, str) and not re.search(r"\d", reply),
            "AI 未按要求引用报告。",
        )
        keys = list(dict.fromkeys(re.findall(r"\[([^\]]+)\]", reply)))
        require(keys and all(k in facts for k in keys), "AI 引用无法核对。")
    # Render only values from the local ledger, never model-authored assertions.
    return {"references": [facts[k] for k in keys], "id": raw["id"], "exclude": exclude}


def present(uid, doc):
    book = doc["book"]
    result = {"id": uid, "kind": doc["kind"], "book": book, "notes": doc.get("notes", {})}
    if "snap" in doc:
        snap = doc["snap"]
        cutoff = book["curve"][-1]["ts"] if book.get("curve") else snap["start"]
        result.update(
            execution_version=snap.get("execution_version", 1),
            settings={k: snap[k] for k in ("start", "end", "fee", "slip", "source")},
            candles={
                k: [r for r in v["rows"] if snap["start"] <= r[0] < cutoff] for k, v in snap["data"].items()
            },
        )
    if book.get("curve"):
        result.update(
            stats=metrics(book), windows=validate_windows(book["curve"]), solo=doc.get("solo", {})
        )
    return result


def portfolio_api(app, raw):
    repo = Repository(app.store)
    op = raw.get("op")
    uid = raw.get("id")
    if op == "versions":
        with app.store.db() as db:
            rows = db.execute("""SELECT * FROM version WHERE json_extract(strategy,'$.market') IS NULL
                OR json_extract(strategy,'$.market')='spot' ORDER BY created DESC""")
            return [
                app.store.version_view(row)
                for row in rows
                if json.loads(row["strategy"])["pair"].endswith("-USDT")
            ]
    if op == "list":
        with app.store.db() as db:
            return [
                dict(row)
                for row in db.execute("""SELECT id,json_extract(body,'$.kind') kind,
                json_extract(body,'$.book.name') name FROM portfolio ORDER BY rowid DESC""")
            ]
    if op == "save":
        doc = {"kind": "配置", "book": create(app.store, raw)}
        return present(repo.add(doc), doc)
    require(isinstance(uid, str), "请先选择组合。")
    with app.store.db() as db:
        row = db.execute("SELECT body FROM portfolio WHERE id=?", (uid,)).fetchone()
    require(row, "组合记录不存在。")
    doc = json.loads(row[0])
    book = doc["book"]
    if op == "run":
        require(doc["kind"] == "配置", "请选择组合配置。")
        snap = capture(book, raw, app.market, app.clock())
        doc = {"kind": "回测", "book": Replay(snap).run(), "snap": snap, "solo": compare(snap)}
        doc["digest"] = digest(doc)
        uid = repo.add(doc)
    elif op == "verify":
        require(doc["kind"] == "回测", "只支持验证历史回测。")
        verify_report(doc)
        return {"verified": True}
    elif op == "paper":
        require(doc["kind"] == "回测", "请从已回测组合创建模拟。")
        verify_report(doc)
        doc = {"kind": "模拟", "book": deepcopy(doc["snap"]["config"]), "snap": doc["snap"]}
        doc["digest"] = digest(doc)
        uid = repo.add(doc)
    elif op in ("control", "step", "note"):

        def apply(current):
            b = current["book"]
            if op == "note":
                oid = raw.get("order")
                require(oid in b["orders"], "委托不存在。")
                current.setdefault("notes", {})[oid] = str(raw.get("note", ""))[:1000]
            else:
                require(current["kind"] == "模拟" and not b.get("finished"), "仅支持未结束的本地模拟。")
                if "digest" in current:
                    verify_report(current)
                if op == "step":
                    advance(current["snap"], b, raw.get("cursor"), raw.get("steps"))
                else:
                    control(b, raw.get("key"), raw.get("status"))
                if "digest" in current:
                    current["digest"] = digest(current)
            return current

        doc = repo.change(uid, apply)
    elif op == "review":
        require(book.get("curve"), "尚无复盘数据。")
        return review(app.research, doc, raw)
    else:
        require(op == "open", "未知组合操作。")
    return present(uid, doc)
