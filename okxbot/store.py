"""SQLite storage for immutable versions, runner settings and owned orders."""

from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import uuid
import zlib

from .okx import ZERO, wire
from .strategy import BARS, EXAMPLE, EXAMPLE_ID, UserError, description, validate_strategy

OPEN_STATES = ("live", "partially_filled")
TERMINAL_STATES = ("filled", "canceled", "mmp_canceled", "rejected")

ORDER_TABLE = """
CREATE TABLE IF NOT EXISTS {table} (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL CHECK(mode IN ('demo', 'live')),
    pair TEXT NOT NULL,
    version TEXT NOT NULL REFERENCES version(id),
    candle INTEGER NOT NULL,
    bar TEXT NOT NULL,
    candle_close INTEGER NOT NULL,
    side TEXT NOT NULL CHECK(side IN ('buy', 'sell')),
    state TEXT NOT NULL,
    settled INTEGER NOT NULL DEFAULT 0,
    remote_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL,
    rules TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    updated INTEGER NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt >= 0),
    UNIQUE(mode, pair, candle, bar, attempt)
);
"""
ORDER_INDEXES = (
    "CREATE INDEX IF NOT EXISTS order_mode_pair ON bot_order(mode, pair, updated)",
    "CREATE UNIQUE INDEX IF NOT EXISTS order_remote_id ON bot_order(mode, remote_id) WHERE remote_id <> ''",
    "CREATE INDEX IF NOT EXISTS order_signal_close ON bot_order(mode, pair, candle_close, side)",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS setting (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS version (
    id TEXT PRIMARY KEY,
    family TEXT NOT NULL,
    revision INTEGER NOT NULL,
    parent TEXT REFERENCES version(id),
    strategy TEXT NOT NULL,
    created INTEGER NOT NULL,
    UNIQUE(family, revision)
);
CREATE TABLE IF NOT EXISTS backtest_report (
    id TEXT PRIMARY KEY,
    created INTEGER NOT NULL,
    version TEXT NOT NULL REFERENCES version(id),
    summary TEXT NOT NULL,
    result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS report_created ON backtest_report(created DESC);
CREATE TABLE IF NOT EXISTS backtest_bundle (
    report_id TEXT PRIMARY KEY REFERENCES backtest_report(id) ON DELETE CASCADE,
    payload BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS backtest_experiment (
    id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL REFERENCES backtest_report(id) ON DELETE CASCADE,
    created INTEGER NOT NULL,
    result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS experiment_report ON backtest_experiment(report_id, created DESC);
CREATE TABLE IF NOT EXISTS instrument_snapshot (
    kind TEXT NOT NULL,
    family TEXT NOT NULL,
    id TEXT NOT NULL,
    expires INTEGER NOT NULL,
    spec TEXT NOT NULL,
    PRIMARY KEY (kind, family, id)
);
CREATE TABLE IF NOT EXISTS credential (
    mode TEXT PRIMARY KEY CHECK(mode IN ('demo', 'live')),
    uid TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    tested INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS runner (
    mode TEXT PRIMARY KEY CHECK(mode IN ('demo', 'live')),
    state TEXT NOT NULL
);
""" + ORDER_TABLE.format(table="bot_order") + """
CREATE TABLE IF NOT EXISTS fill (
    order_id TEXT NOT NULL REFERENCES bot_order(id),
    bill TEXT NOT NULL,
    ts INTEGER NOT NULL,
    qty TEXT NOT NULL,
    price TEXT NOT NULL,
    fee TEXT NOT NULL,
    fee_ccy TEXT NOT NULL,
    PRIMARY KEY(order_id, bill)
);
CREATE TABLE IF NOT EXISTS demo_order_receipt (
    order_id TEXT PRIMARY KEY REFERENCES bot_order(id) ON DELETE CASCADE,
    quantity TEXT NOT NULL,
    state TEXT NOT NULL,
    checked INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_risk_event (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS demo_signal (
    version TEXT NOT NULL,
    pair TEXT NOT NULL,
    bar TEXT NOT NULL,
    ts INTEGER NOT NULL,
    side TEXT NOT NULL,
    recorded INTEGER NOT NULL,
    rules TEXT NOT NULL,
    note TEXT NOT NULL,
    PRIMARY KEY(version, pair, bar, ts, side)
);
"""


def as_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class Book:
    qty: Decimal = ZERO
    entry: Decimal = ZERO
    opening_qty: Decimal = ZERO
    day_cash: Decimal = ZERO
    opened: int = 0


def book_for_fills(rows, pair, midnight):
    base, quote = pair.split("-")
    qty = entry = opening_qty = day_cash = ZERO
    opened = 0
    for row in rows:
        size, px, fee = (Decimal(row[key]) for key in ("qty", "price", "fee"))
        fee_ccy = row["fee_ccy"]
        if fee and fee_ccy not in (base, quote):
            raise UserError(f"有以 {fee_ccy} 收取的手续费，当前无法核算日内盈亏，已暂停该交易对委托。")
        base_fee = fee if fee_ccy == base else ZERO
        quote_fee = fee if fee_ccy == quote else ZERO
        if row["side"] == "buy":
            received = size + base_fee
            if received <= 0:
                raise UserError("买入净数量异常，已暂停该交易对委托。")
            if qty == ZERO:
                opened = row["ts"]
            entry = (qty * entry + received * px) / (qty + received)
            qty += received
            cash = -size * px + quote_fee
        else:
            qty -= size - base_fee
            cash = size * px + quote_fee
            if qty < 0:
                raise UserError("成交明细与机器人仓位不一致，已暂停该交易对委托。")
            if qty == 0:
                entry = ZERO
        if row["ts"] < midnight:
            opening_qty = qty
        else:
            day_cash += cash
    return Book(qty, entry, opening_qty, day_cash, opened if qty else 0)


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            self.migrate_orders(db)
            for statement in ORDER_INDEXES:
                db.execute(statement)
            db.execute("INSERT OR IGNORE INTO setting VALUES ('instance', ?)", (uuid.uuid4().hex,))
            db.execute("INSERT OR IGNORE INTO version VALUES (?, ?, 1, NULL, ?, 0)",
                       (EXAMPLE_ID, EXAMPLE_ID, as_json(EXAMPLE)))
            self.instance = db.execute("SELECT value FROM setting WHERE key = 'instance'").fetchone()[0]

    @staticmethod
    def migrate_orders(db):
        columns = {row["name"] for row in db.execute("PRAGMA table_info(bot_order)")}
        if "attempt" in columns:
            return
        # Rebuild the table in one transaction while preserving order IDs referenced by fills.
        db.execute("PRAGMA foreign_keys = OFF")
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(bot_order)")}
                if "attempt" in columns:
                    return
                db.execute(ORDER_TABLE.format(table="bot_order_new"))
                rows = (db.execute("SELECT * FROM bot_order") if "bar" in columns else
                        db.execute("""SELECT bot_order.*, json_extract(version.strategy, '$.bar') AS bar
                                      FROM bot_order JOIN version ON version.id = bot_order.version"""))
                for row in rows:
                    close = row["candle_close"] if "candle_close" in columns else row["candle"] + BARS[row["bar"]][0]
                    db.execute("""INSERT INTO bot_order_new
                                  (id, mode, pair, version, candle, bar, candle_close, side, state,
                                   settled, remote_id, payload, rules, message, updated)
                                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                               (row["id"], row["mode"], row["pair"], row["version"], row["candle"], row["bar"], close,
                                row["side"], row["state"], row["settled"], row["remote_id"], row["payload"],
                                row["rules"], row["message"], row["updated"]))
                if db.execute("SELECT count(*) FROM bot_order").fetchone()[0] != db.execute(
                        "SELECT count(*) FROM bot_order_new").fetchone()[0]:
                    raise UserError("委托迁移记录不完整，请从备份检查策略与委托。")
                db.execute("DROP TABLE bot_order")
                db.execute("ALTER TABLE bot_order_new RENAME TO bot_order")
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise UserError("订单与成交的关联检查失败，请从备份恢复。")
        finally:
            db.execute("PRAGMA foreign_keys = ON")

    @contextmanager
    def db(self, immediate=False):
        db = sqlite3.connect(str(self.path), timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if immediate:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def version_view(row):
        value = dict(row)
        value["strategy"] = json.loads(row["strategy"])
        value["summary"] = description(value["strategy"])
        value["template"] = row["id"] == EXAMPLE_ID
        return value

    def versions(self):
        with self.db() as db:
            rows = db.execute("""SELECT * FROM version WHERE json_extract(strategy, '$.market') IS NULL
                              ORDER BY created DESC, revision DESC, id""").fetchall()
        return [self.version_view(row) for row in rows]

    def version(self, version_id):
        if not isinstance(version_id, str) or not version_id or len(version_id) > 64:
            raise UserError("请先选择或保存一个策略版本。")
        with self.db() as db:
            row = db.execute("SELECT * FROM version WHERE id = ?", (version_id,)).fetchone()
        if row is None:
            raise UserError("找不到该策略版本，请刷新列表。")
        return self.version_view(row)

    def save(self, raw, parent, now):
        strategy = validate_strategy(raw)
        version_id = uuid.uuid4().hex
        family, revision = version_id, 1
        with self.db(immediate=True) as db:
            if parent is not None:
                if not isinstance(parent, str) or parent == EXAMPLE_ID:
                    raise UserError("请复制内置示例再编辑。")
                row = db.execute("""SELECT family FROM version WHERE id = ?
                                   AND json_extract(strategy, '$.market') IS NULL""", (parent,)).fetchone()
                if row is None:
                    raise UserError("原策略版本已失效，请刷新列表。")
                family = row["family"]
                revision = db.execute("SELECT MAX(revision) FROM version WHERE family = ?", (family,)).fetchone()[0] + 1
            db.execute("INSERT INTO version VALUES (?, ?, ?, ?, ?, ?)",
                       (version_id, family, revision, parent, as_json(strategy), now))
        return self.version(version_id)

    def save_research_backtest(self, strategy, result, now, bundle, previous_id=None):
        payload = self.compress_bundle(bundle)
        with self.db(immediate=True) as db:
            previous = None
            if previous_id is not None:
                if not isinstance(previous_id, str) or len(previous_id) > 64:
                    raise UserError("上一版策略编号无效，请重新打开对话回测。")
                row = db.execute("SELECT * FROM version WHERE id=?", (previous_id,)).fetchone()
                if row is not None:
                    previous = self.version_view(row)
                    if previous["strategy"].get("market") != strategy.get("market"):
                        previous = None
            if previous and previous["strategy"] == strategy:
                version = previous
            else:
                version_id = uuid.uuid4().hex
                family, revision, parent = version_id, 1, None
                if previous and not previous["template"]:
                    family, parent = previous["family"], previous["id"]
                    revision = db.execute("SELECT MAX(revision) FROM version WHERE family = ?",
                                          (family,)).fetchone()[0] + 1
                data = as_json(strategy)
                db.execute("INSERT INTO version VALUES (?, ?, ?, ?, ?, ?)",
                           (version_id, family, revision, parent, data, now))
                version = self.version_view({"id": version_id, "family": family, "revision": revision,
                                             "parent": parent, "strategy": data, "created": now})
            return self.insert_backtest(db, dict(result, version=version), now, payload)

    @staticmethod
    def compress_bundle(bundle):
        return zlib.compress(as_json(bundle).encode("utf-8")) if bundle is not None else None

    def save_backtest(self, result, now, bundle=None):
        payload = self.compress_bundle(bundle)
        with self.db() as db:
            return self.insert_backtest(db, result, now, payload)

    @staticmethod
    def insert_backtest(db, result, now, payload):
        report_id = uuid.uuid4().hex
        version = result["version"]
        strategy = version["strategy"]
        summary = {
            "id": report_id, "created": now, "revision": version["revision"],
            "name": strategy["name"], "pair": strategy["pair"], "bar": strategy["bar"],
            "settings": result["settings"], "metrics": result["metrics"],
        }
        if result.get("provenance"):
            summary["provenance"] = result["provenance"]
        report = dict(result, id=report_id, created=now)
        db.execute("INSERT INTO backtest_report VALUES (?, ?, ?, ?, ?)",
                   (report_id, now, version["id"], as_json(summary), as_json(report)))
        if payload is not None:
            db.execute("INSERT INTO backtest_bundle VALUES (?, ?)", (report_id, payload))
        return report

    def backtests(self):
        with self.db() as db:
            rows = db.execute("SELECT summary FROM backtest_report ORDER BY created DESC, rowid DESC").fetchall()
        return [json.loads(row["summary"]) for row in rows]

    def backtest(self, report_id):
        with self.db() as db:
            row = db.execute("SELECT result FROM backtest_report WHERE id=?", (report_id,)).fetchone()
        if row is None:
            raise UserError("找不到这份回测报告，请刷新回测记录。")
        return json.loads(row["result"])

    def backtest_bundle(self, report_id):
        with self.db() as db:
            row = db.execute("""SELECT b.payload FROM backtest_report r LEFT JOIN backtest_bundle b
                                ON r.id=b.report_id WHERE r.id=?""", (report_id,)).fetchone()
        if row is None:
            raise UserError("找不到这份回测报告，请刷新回测记录。")
        if row["payload"] is None:
            raise UserError("这份旧报告没有保存完整输入。可以查看原结果，重新回测可生成可复核的数据包。")
        try:
            return json.loads(zlib.decompress(row["payload"]))
        except (ValueError, TypeError, zlib.error):
            raise UserError("这份报告的数据包无法读取，请核对备份。") from None

    def save_experiment(self, report_id, result, now):
        saved = dict(result, id=uuid.uuid4().hex, created=now)
        with self.db() as db:
            db.execute("INSERT INTO backtest_experiment VALUES (?, ?, ?, ?)",
                       (saved["id"], report_id, now, as_json(saved)))
        return saved

    def experiments(self, report_id, experiment_id=None):
        with self.db() as db:
            if experiment_id is None:
                return [dict(row) for row in db.execute("""SELECT id, created, json_extract(result, '$.mode') AS mode,
                                      json_extract(result, '$.outcome') AS outcome
                               FROM backtest_experiment WHERE report_id=? ORDER BY created DESC, rowid DESC""",
                               (report_id,))]
            row = db.execute("""SELECT result FROM backtest_experiment WHERE report_id=? AND id=?""",
                             (report_id, experiment_id)).fetchone()
        if row is None:
            raise UserError("找不到这次参数验证记录。")
        return json.loads(row["result"])

    def remember_instruments(self, kind, rows):
        snapshots = [(kind, row["instFamily"], row["instId"], int(row["expTime"]), as_json(row))
                     for row in rows if row.get("instFamily") and row.get("instId")
                     and str(row.get("expTime", "")).isdigit()]
        if snapshots:
            with self.db() as db:
                db.executemany("""INSERT INTO instrument_snapshot VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(kind, family, id) DO UPDATE SET expires=excluded.expires, spec=excluded.spec
                                WHERE spec != excluded.spec""", snapshots)

    def expired_instruments(self, kind, family, now):
        with self.db() as db:
            rows = db.execute("""SELECT spec FROM instrument_snapshot
                               WHERE kind = ? AND (? = '' OR family = ?) AND expires BETWEEN ? AND ?""",
                              (kind, family, family, now - 90 * 86_400_000, now)).fetchall()
        return [dict(json.loads(row["spec"]), state="expired") for row in rows]

    def instrument_snapshot(self, kind, family, pair):
        with self.db() as db:
            row = db.execute("""SELECT spec FROM instrument_snapshot WHERE kind = ? AND id = ?
                               AND (? = '' OR family = ?)""", (kind, pair, family, family)).fetchone()
        return json.loads(row["spec"]) if row else None

    def credential(self, mode):
        with self.db() as db:
            row = db.execute("SELECT * FROM credential WHERE mode = ?", (mode,)).fetchone()
        return dict(row) if row else None

    def save_credential(self, mode, uid, fingerprint, now):
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO credential VALUES (?, ?, ?, ?)", (mode, uid, fingerprint, now))

    def runner(self, mode):
        with self.db() as db:
            row = db.execute("SELECT state FROM runner WHERE mode = ?", (mode,)).fetchone()
        return json.loads(row["state"]) if row else {"mode": mode, "status": "idle", "paused": False}

    @staticmethod
    def save_runner(db, state):
        db.execute("INSERT OR REPLACE INTO runner VALUES (?, ?)", (state["mode"], as_json(state)))

    def update_runner(self, state):
        with self.db() as db:
            self.save_runner(db, state)

    def intent(self, state, client_id, candle, side, payload, rules, now):
        bar = state["bar"]
        attempt = payload.get("exit_attempt", 0)
        if attempt:
            bar = payload["exit_bar"]
        with self.db(immediate=True) as db:
            close = candle + BARS[bar][0]
            params = (state["mode"], state["pair"], close, side, attempt)
            existing = db.execute("""SELECT 1 FROM bot_order
                                     WHERE mode=? AND pair=? AND candle_close=? AND side=? AND attempt=?""",
                                  params).fetchone()
            if existing:
                return False
            if attempt and (state["mode"] != "demo" or side != "sell" or not db.execute(
                    """SELECT 1 FROM bot_order WHERE mode=? AND pair=? AND candle_close=? AND side=?
                       AND attempt=? AND settled=1 AND state IN ('filled', 'canceled', 'mmp_canceled', 'rejected')""",
                    (*params[:-1], attempt - 1)).fetchone()):
                return False
            result = db.execute(
                """INSERT INTO bot_order (id, mode, pair, version, candle, bar, candle_close, side,
                                          state, payload, rules, updated, attempt)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'submitting', ?, ?, ?, ?)
                   ON CONFLICT DO NOTHING""",
                (client_id, state["mode"], state["pair"], state["version"], candle, bar,
                 close, side,
                 as_json(payload), as_json(rules), now, attempt),
            )
            if result.rowcount != 1:
                return False
            self.save_runner(db, state)
            return result.rowcount == 1

    def update_order(self, client_id, state, now, message="", remote_id="", settled=False):
        with self.db() as db:
            db.execute(
                """UPDATE bot_order SET state=?, updated=?, message=?, settled=?,
                   remote_id=COALESCE(NULLIF(?, ''), remote_id) WHERE id=?""",
                (state, now, message, int(settled), remote_id, client_id),
            )

    def unsettled(self, mode, pair=None):
        with self.db() as db:
            rows = db.execute(
                "SELECT * FROM bot_order WHERE mode=? AND (? IS NULL OR pair=?) AND settled=0 ORDER BY candle",
                (mode, pair, pair),
            ).fetchall()
        return [dict(row) for row in rows]

    def find_order(self, mode, client_id, remote_id):
        with self.db() as db:
            if remote_id:
                row = db.execute("SELECT * FROM bot_order WHERE mode=? AND remote_id=?", (mode, remote_id)).fetchone()
                if row:
                    return dict(row)
            row = db.execute("SELECT * FROM bot_order WHERE mode=? AND id=?", (mode, client_id)).fetchone()
        return dict(row) if row else None

    def sync_fills(self, order, state, remote_id, fills, cumulative, now, message):
        with self.db(immediate=True) as db:
            for fill in fills:
                values = (order["id"], fill["bill"], fill["ts"], fill["qty"], fill["price"], fill["fee"], fill["fee_ccy"])
                old = db.execute("SELECT * FROM fill WHERE order_id=? AND bill=?", values[:2]).fetchone()
                if old and tuple(old) != values:
                    raise UserError("OKX 已登记的逐笔成交数据发生变化，请检查交易所成交明细。")
                if old is None:
                    db.execute("INSERT INTO fill VALUES (?, ?, ?, ?, ?, ?, ?)", values)
            rows = db.execute("SELECT qty FROM fill WHERE order_id=?", (order["id"],)).fetchall()
            total = sum((Decimal(row["qty"]) for row in rows), ZERO)
            complete = total == cumulative
            if total > cumulative:
                raise UserError("OKX 逐笔成交合计超过委托累计成交，请稍后重新对账。")
            settled = complete and state in TERMINAL_STATES
            db.execute("UPDATE bot_order SET state=?, remote_id=?, settled=?, updated=?, message=? WHERE id=?",
                       (state, remote_id, int(settled), now, message, order["id"]))
            if order["mode"] == "demo":
                db.execute("INSERT OR REPLACE INTO demo_order_receipt VALUES (?, ?, ?, ?)",
                           (order["id"], wire(cumulative), state, now))
        return complete

    def fill_size(self, client_id):
        with self.db() as db:
            rows = db.execute("SELECT qty FROM fill WHERE order_id=?", (client_id,)).fetchall()
        return sum((Decimal(row["qty"]) for row in rows), ZERO)

    def has_fill(self, client_id, bill):
        with self.db() as db:
            row = db.execute("SELECT 1 FROM fill WHERE order_id=? AND bill=?", (client_id, bill)).fetchone()
        return row is not None

    def books(self, mode, base, midnight):
        with self.db() as db:
            rows = db.execute(
                """SELECT o.pair, o.side, f.* FROM fill f JOIN bot_order o ON f.order_id=o.id
                   WHERE o.mode=? AND o.pair LIKE ?
                   ORDER BY f.ts, LENGTH(f.bill), f.bill""",
                (mode, base + "-%"),
            ).fetchall()
        grouped = {}
        for row in rows:
            grouped.setdefault(row["pair"], []).append(row)
        return {pair: book_for_fills(items, pair, midnight) for pair, items in grouped.items()}

    def demo_books(self, quote, midnight):
        with self.db() as db:
            rows = db.execute("""SELECT o.pair, o.side, f.* FROM fill f JOIN bot_order o ON f.order_id=o.id
                   WHERE o.mode='demo' AND (? IS NULL OR o.pair LIKE ?) ORDER BY f.ts, LENGTH(f.bill), f.bill""",
                              (quote, "%-" + quote if quote is not None else None)).fetchall()
        grouped = {}
        for row in rows:
            grouped.setdefault(row["pair"], []).append(row)
        return {pair: book_for_fills(items, pair, midnight) for pair, items in grouped.items()}

    def demo_has_unsettled(self):
        with self.db() as db:
            return db.execute("SELECT 1 FROM bot_order WHERE mode='demo' AND settled=0 LIMIT 1").fetchone() is not None

    def demo_flag(self, key):
        with self.db() as db:
            row = db.execute("SELECT value FROM setting WHERE key=?", ("demo_risk:" + key,)).fetchone()
        return json.loads(row["value"]) if row else None

    def demo_risk_update(self, ts, kind, message, flag=None, value=None):
        with self.db(immediate=True) as db:
            if flag is not None:
                db.execute("INSERT OR REPLACE INTO setting VALUES (?, ?)", ("demo_risk:" + flag, as_json(value)))
            db.execute("INSERT INTO demo_risk_event(ts, kind, message) VALUES (?, ?, ?)", (ts, kind, message))

    def demo_signals(self, state, ts):
        signal = state["last_signal"]
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO demo_signal VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (state["version"], state["pair"], state["bar"], signal["ts"], signal["side"], ts,
                        as_json(signal["rules"]), signal["note"]))

    def demo_audit(self, pair):
        with self.db() as db:
            events = [dict(row) for row in db.execute("SELECT * FROM demo_risk_event ORDER BY id DESC LIMIT 40")]
            signals = [dict(row) for row in db.execute("""SELECT ts, side, bar, rules, note, version, recorded
                       FROM demo_signal WHERE pair=? ORDER BY recorded DESC LIMIT 25""", (pair,))]
            orders = [dict(row) for row in db.execute("""SELECT o.id, o.remote_id, o.candle_close, o.bar, o.side,
                       o.state, o.settled, o.payload, r.quantity AS exchange_qty, r.checked AS exchange_checked
                       FROM bot_order o LEFT JOIN demo_order_receipt r ON r.order_id=o.id
                       WHERE o.mode='demo' AND o.pair=? ORDER BY o.settled, o.updated DESC LIMIT 25""", (pair,))]
            fills = [dict(row) for row in db.execute("""SELECT f.*, o.side FROM fill f JOIN bot_order o ON f.order_id=o.id
                   WHERE o.mode='demo' AND o.pair=? ORDER BY f.ts, LENGTH(f.bill), f.bill""", (pair,))]
        totals = {}
        position = ZERO
        known = True
        base, _, quote = pair.partition("-") if pair else ("", "", "")
        for row in fills:
            quantity, fee = Decimal(row["qty"]), Decimal(row["fee"])
            totals[row["order_id"]] = totals.get(row["order_id"], ZERO) + quantity
            if fee and row["fee_ccy"] not in (base, quote):
                known = False
            position += (quantity if row["side"] == "buy" else -quantity) + (fee if row["fee_ccy"] == base else ZERO)
            row["position_after"] = wire(position) if known else None
        for row in orders:
            payload = json.loads(row.pop("payload"))
            row.update(signal_ts=payload.get("signal_ts", row["candle_close"]), requested=payload["sz"],
                       local_qty=wire(totals.get(row["id"], ZERO)))
            row["matched"] = (Decimal(row["local_qty"]) == Decimal(row["exchange_qty"])
                              if row["exchange_qty"] is not None else None)
        for row in signals:
            row["rules"] = json.loads(row["rules"])
        return {"events": events, "signals": signals, "orders": orders, "fills": fills[-30:][::-1],
                "position": wire(position) if known else None}

    def details(self, mode, pair):
        with self.db() as db:
            orders = db.execute(
                """SELECT id, side, state, candle, bar, candle_close, updated, payload, rules, message, remote_id, settled
                   FROM bot_order WHERE mode=? AND pair=? ORDER BY settled, updated DESC LIMIT 25""",
                (mode, pair),
            ).fetchall()
            fills = db.execute(
                """SELECT f.ts, f.qty, f.price, f.fee, f.fee_ccy, o.id, o.side, o.rules
                   FROM fill f JOIN bot_order o ON f.order_id=o.id WHERE o.mode=? AND o.pair=?
                   ORDER BY f.ts DESC, LENGTH(f.bill) DESC, f.bill DESC LIMIT 30""",
                (mode, pair),
            ).fetchall()
        order_view = []
        for row in orders:
            view = dict(row)
            payload = json.loads(view.pop("payload"))
            view.update(price=payload["px"], quantity=payload["sz"], rules=json.loads(view["rules"]),
                        signal_ts=payload.get("signal_ts", view["candle_close"]))
            order_view.append(view)
        return order_view, [dict(row, rules=json.loads(row["rules"])) for row in fills]
