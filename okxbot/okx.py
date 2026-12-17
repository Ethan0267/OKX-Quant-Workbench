"""OKX v5 REST adapter. Private requests never follow redirects."""

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
from math import isfinite
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .strategy import HOUR, Candle, UserError

BASE_URL = "https://openapi.okx.com"
MODES = ("demo", "live")
ZERO = Decimal(0)
MAX_RESPONSE = 4 * 1024 * 1024
ORDER_TTL_MS = 10_000
CATALOG_TYPES = ("SPOT", "MARGIN", "SWAP", "FUTURES", "OPTION")
OPTION_FAMILIES = ("BTC-USD", "ETH-USD", "BTC-USD_UM", "ETH-USD_UM", "SOL-USD_UM", "XAU-USD_UM", "HYPE-USD_UM")

ERRORS = {
    "50004": "OKX 请求超时，请核对委托状态。",
    "50011": "OKX 请求达到限速，请稍后重试。",
    "50101": "API Key 与交易环境不匹配，请核对模拟盘和实盘凭证。",
    "50102": "请求时间与 OKX 不一致，请检查 Mac 的自动日期和时间。",
    "50105": "Passphrase 校验失败，请填写创建 API Key 时设置的密码。",
    "50110": "当前出口 IP 不在 API Key 的绑定范围内，请核对 OKX 设置。",
    "50111": "API Key 无效，请核对凭证或重新创建。",
    "50113": "API 签名无效，请核对 Secret Key。",
    "51000": "委托参数无效，请检查交易对、价格和数量。",
    "51001": "OKX 无此交易产品，请检查交易对。",
    "51006": "委托价格超出 OKX 限价范围。",
    "51007": "委托数量低于 OKX 最小下单量。",
    "51008": "现货可用余额不足，请检查交易账户资金。",
    "51009": "OKX 限制该账户交易，请检查账户状态。",
    "51120": "委托数量低于 OKX 最小下单量。",
    "51121": "委托数量不符合 OKX 下单步长。",
    "51603": "OKX 暂未查到这笔委托。",
}
DEFINITE_REJECTIONS = frozenset(("51000", "51001", "51006", "51007", "51008", "51009", "51120", "51121"))


class ApiError(UserError):
    def __init__(self, code, message=None):
        cleaned = str(code)
        self.code = cleaned if re.fullmatch(r"[a-zA-Z0-9_]{1,32}", cleaned) else "response"
        super().__init__(message or f"{ERRORS.get(self.code, 'OKX 请求失败，请检查交易权限和账户状态。')}（{self.code}）")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def decimal(value, label, blank=None):
    if value in (None, "") and blank is not None:
        return blank
    try:
        result = Decimal(str(value))
        if result.is_finite() and abs(result) <= Decimal("1e18") and result.as_tuple().exponent >= -24:
            return result
    except (InvalidOperation, ValueError):
        pass
    raise UserError(f"交易所返回的{label}异常，请重新对账。")


def positive(value, label):
    result = decimal(value, label)
    if result <= 0:
        raise UserError(f"交易所返回的{label}无效或暂无可用报价。")
    return result


def wire(value):
    return format(value, "f")


def now_ms():
    return int(time.time() * 1000)


@dataclass(frozen=True)
class Instrument:
    base: str
    quote: str
    tick: Decimal
    lot: Decimal
    minimum: Decimal
    max_size: Decimal
    max_usd: Decimal
    quote_param: str


@dataclass(frozen=True)
class Ticker:
    ts: int
    bid: Decimal
    ask: Decimal
    last: Decimal


@dataclass(frozen=True)
class Balance:
    available: Decimal
    cash: Decimal
    usd: Decimal = ZERO


def timestamp(value, label):
    try:
        result = int(value)
        if result > 0:
            return result
    except (TypeError, ValueError, OverflowError):
        pass
    raise UserError(f"交易所返回的{label}时间戳异常，请重新对账。")


class OKX:
    def __init__(self, mode=None, credentials=None, opener=None):
        if mode not in (*MODES, None) or bool(mode) != bool(credentials):
            raise ValueError("Private clients require a mode and credentials")
        self.mode = mode
        self.credentials = credentials
        self.opener = opener or build_opener(NoRedirect())

    def request(self, path, params=None, payload=None, expires=False, expires_at=None):
        target = path + ("?" + urlencode(params) if params else "")
        method = "GET" if payload is None else "POST"
        body = "" if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        headers = {"Accept": "application/json", "User-Agent": "OKX-Spot-Workbench/1"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if self.credentials:
            key = self.credentials
            stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            prehash = (stamp + method + target + body).encode()
            signature = hmac.new(key["secret"].encode(), prehash, hashlib.sha256).digest()
            headers.update({
                "OK-ACCESS-KEY": key["key"], "OK-ACCESS-SIGN": base64.b64encode(signature).decode(),
                "OK-ACCESS-TIMESTAMP": stamp, "OK-ACCESS-PASSPHRASE": key["passphrase"],
            })
            if self.mode == "demo":
                headers["x-simulated-trading"] = "1"
            if expires:
                headers["expTime"] = str(expires_at if expires_at is not None else now_ms() + ORDER_TTL_MS)
        request = Request(BASE_URL + target, data=body.encode() if payload is not None else None,
                          method=method, headers=headers)
        try:
            try:
                with self.opener.open(request, timeout=8) as response:
                    raw = response.read(MAX_RESPONSE + 1)
                    status = response.status
            except HTTPError as response:
                with response:
                    raw = response.read(MAX_RESPONSE + 1)
                    status = response.code
        except (OSError, URLError) as exc:
            raise ApiError("network", "无法连接 OKX。请检查 Mac 网络、代理设置及 OKX API 是否可访问。") from exc

        try:
            message = json.loads(raw) if len(raw) <= MAX_RESPONSE else None
        except (ValueError, UnicodeError):
            message = None
        if not isinstance(message, dict) or "code" not in message:
            raise ApiError("response", f"OKX 返回非预期响应（HTTP {status}）。请检查网络或稍后重试。")
        code, rows = str(message["code"]), message.get("data")
        if payload is not None and isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict):
            row_code = str(rows[0].get("sCode", ""))
            if row_code and row_code != "0" and 200 <= status < 500:
                raise ApiError(row_code)
        if code != "0":
            if status >= 500:
                raise ApiError("server", "OKX 服务端异常，委托请求结果需要查单确认。")
            raise ApiError(code)
        if not 200 <= status < 300 or not isinstance(rows, list):
            raise ApiError("response", "OKX 响应格式异常，请稍后重新对账。")
        return rows

    @staticmethod
    def one(rows, label):
        if len(rows) != 1 or not isinstance(rows[0], dict):
            raise ApiError("response", f"OKX 未返回有效的{label}。")
        return rows[0]

    def account(self):
        row = self.one(self.request("/api/v5/account/config"), "账户配置")
        uid = row.get("uid")
        if not isinstance(uid, str) or not uid.isdigit():
            raise UserError("无法识别 OKX 账户 ID，请核对凭证。")
        perms = {permission.strip() for permission in str(row.get("perm", "")).split(",")}
        if not {"read_only", "trade"}.issubset(perms) or "withdraw" in perms:
            raise UserError("请为 API Key 设置读取和交易权限，并关闭提币权限。")
        account_mode = row.get("acctLv")
        if self.mode == "demo":
            if account_mode in ("3", "4"):
                raise UserError("OKX 模拟账户当前是进阶保证金模式。请在模拟交易设置中选现货模式或合约模式。")
            if account_mode not in ("1", "2"):
                raise UserError("OKX 返回了无法识别的模拟账户模式，请在模拟交易设置中核对。")
            if account_mode == "1" and row.get("enableSpotBorrow") in (True, "true"):
                raise UserError("OKX 模拟账户的现货借币当前已开启。请在模拟交易设置中关闭现货借币，再测试连接。")
        elif account_mode != "1" or row.get("enableSpotBorrow") in (True, "true"):
            raise UserError("请在 OKX 将交易账户设为现货模式并关闭现货借币。")
        return uid

    def balances(self):
        row = self.one(self.request("/api/v5/account/balance"), "交易账户余额")
        accounts = row.get("details")
        if not isinstance(accounts, list):
            raise UserError("OKX 余额明细格式异常，请重新对账。")
        result = {}
        for detail in accounts:
            ccy = detail.get("ccy")
            if not ccy or ccy in result:
                raise UserError("OKX 余额币种异常，请重新对账。")
            available = decimal(detail.get("availBal"), "可用余额", ZERO)
            cash = decimal(detail.get("cashBal"), "现货余额", ZERO)
            if self.mode == "demo":
                # Trading-account buying power must not be used as spot cash.
                available = max(ZERO, min(available, cash))
            usd_value = decimal(detail.get("eqUsd"), "美元权益", ZERO)
            equity = decimal(detail.get("eq"), "币种权益", ZERO)
            result[ccy] = Balance(available, cash, usd_value / equity if equity > 0 else ZERO)
        return result

    def catalog_rows(self, kind, family=""):
        if kind not in CATALOG_TYPES or (kind == "OPTION" and family not in OPTION_FAMILIES):
            raise UserError("请选择有效的交易类型和期权标的。")
        params = {"instType": kind}
        if kind == "OPTION":
            params["instFamily"] = family
        rows = self.request("/api/v5/public/instruments", params)
        return [row for row in rows if isinstance(row, dict) and row.get("state") == "live"
                and row.get("instType") == kind and (kind != "OPTION" or row.get("instFamily") == family)]

    @staticmethod
    def catalog_summary(kind, rows):
        fields = {
            "quote": "quoteCcy", "settle": "settleCcy", "lever": "lever", "expires": "expTime",
            "side": "optType", "strike": "stk", "category": "instCategory", "rule": "ruleType",
            "family": "instFamily", "contract": "ctType", "state": "state",
        }
        instruments = {}
        pattern = (r"[A-Z0-9]{1,16}-[A-Z0-9]{1,16}" if kind in ("SPOT", "MARGIN")
                   else r"[A-Z0-9_.-]{1,80}")
        for row in rows:
            code = row.get("instId")
            if not isinstance(code, str) or not re.fullmatch(pattern, code):
                continue
            instruments[code] = {"id": code, **{key: str(row.get(field) or "") for key, field in fields.items()}}
        return [instruments[code] for code in sorted(instruments)]

    def catalog(self, kind, family=""):
        return self.catalog_summary(kind, self.catalog_rows(kind, family))

    def spot_catalog(self):
        return [row["id"] for row in self.catalog("SPOT")]

    def historical_instrument(self, kind, pair, family=""):
        params = {"instType": kind, "instId": pair}
        if kind == "OPTION":
            params["instFamily"] = family
        rows = self.request("/api/v5/public/instruments", params)
        if not rows:
            raise ApiError("51001", "OKX 公开目录找不到该品种的规格。请刷新品种并重新选择。")
        row = self.one(rows, "回测品种规格")
        if row.get("instId") != pair or row.get("instType") != kind:
            raise UserError("OKX 返回的品种规格与所选品种不一致。")
        return row

    def option_tick_bands(self, family):
        row = self.one(self.request("/api/v5/public/instrument-tick-bands", {
            "instType": "OPTION", "instFamily": family,
        }), "期权价格档位")
        if row.get("instFamily") != family or not row.get("tickBand"):
            raise UserError("OKX 未返回所选期权的价格档位。")
        return [(decimal(band.get("minPx"), "价格档位"), positive(band.get("tickSz"), "价格步长"))
                for band in row["tickBand"]]

    def delivery_price(self, spec, expiry):
        rows = self.request("/api/v5/public/delivery-exercise-history", {
            "instType": spec["instType"], "instFamily": spec["instFamily"], "after": expiry + 1, "limit": 1,
        })
        for row in rows:
            if timestamp(row.get("ts"), "交割时间") == expiry:
                for item in row["details"]:
                    if item.get("insId") == spec["instId"]:
                        return positive(item.get("px"), "到期结算指数")
        raise UserError("OKX 未提供该合约的到期结算记录。可把结束日期改为到期前。")

    def daily_settlements(self, spec, start, end):
        prices = {}
        cursor = end
        while cursor > start:
            rows = self.request("/api/v5/public/settlement-history", {
                "instFamily": spec["instFamily"], "after": cursor, "limit": 100,
            })
            if not rows:
                break
            oldest = cursor
            for row in rows:
                ts = timestamp(row.get("ts"), "每日结算时间")
                if ts >= cursor:
                    raise UserError("每日结算记录分页未向前推进，无法验证历史结算。")
                oldest = min(oldest, ts)
                if ts < start:
                    continue
                for item in row["details"]:
                    if item.get("instId") == spec["instId"]:
                        price = positive(item.get("settlePx"), "每日结算价格")
                        if prices.setdefault(ts, price) != price:
                            raise UserError("同一时刻的历史结算价格不一致。")
            cursor = oldest
            if len(rows) < 100:
                break
        return sorted(prices.items())

    def stock_actions(self, pair, start, end):
        page = self.one(self.request("/api/v5/public/corporate-actions", {
            "instId": pair, "limit": 100,
        }), "公司行动")
        if page.get("dataStatus") != "SUCCESS" or page.get("nextAfter"):
            raise UserError("OKX 公司行动记录不完整，请稍后重试。")
        actions = []
        for item in page.get("events", ()):
            if not any(row.get("instId") == pair for row in item.get("instruments", ())):
                continue
            try:
                ts = int(datetime.fromisoformat(item["plannedCutoverAt"].replace("Z", "+00:00")).timestamp() * 1000)
            except (KeyError, ValueError, TypeError):
                continue
            if start <= ts < end:
                actions.append((ts, item.get("actionType")))
        return actions

    def position_tiers(self, kind, mode, spec):
        params = {"instType": kind, "tdMode": mode}
        if kind == "MARGIN":
            params["instId"] = spec["instId"]
        else:
            params["instFamily"] = spec["instFamily"]
        rows = self.request("/api/v5/public/position-tiers", params)
        if not rows:
            raise UserError("OKX 未返回该品种在所选模式下的仓位档位。请选择其他保证金模式。")
        return rows

    def funding_history(self, pair, start, end):
        result = {}
        # Include the next settlement when it is already available, so a
        # missing last record can be detected in historical windows.
        cursor = end + 8 * HOUR + 1
        covered = False
        while cursor > start:
            rows = self.request("/api/v5/public/funding-rate-history", {
                "instId": pair, "after": cursor, "limit": 400,
            })
            if not rows:
                break
            oldest = cursor
            for row in rows:
                if row.get("instId") != pair:
                    raise UserError("OKX 返回的资金费率与所选合约不一致。")
                ts = timestamp(row.get("fundingTime"), "资金费")
                oldest = min(ts, oldest)
                if ts >= cursor or ts % HOUR:
                    raise UserError("OKX 资金费时间与预期整点结算不符，无法验证覆盖。")
                rate = decimal(row.get("realizedRate"), "实际资金费率")
                if ts in result and rate != result[ts]:
                    raise UserError("同一时间返回不同的实付资金费率，无法核对。")
                result[ts] = rate
            if oldest >= cursor:
                raise UserError("OKX 资金费率分页未推进，请稍后重试。")
            cursor = oldest
        times = sorted(result)
        left = max((t for t in times if t <= start), default=None)
        if left is not None:
            relevant = [t for t in times if t >= left]
            right = next((t for t in relevant if t >= end), None)
            if right is not None:
                relevant = [t for t in relevant if t <= right]
            gaps = {b - a for a, b in zip(relevant, relevant[1:])}
            # A changing cadence and a dropped event can produce identical
            # timestamps. Require one consistent observed cadence in the span.
            if len(gaps) == 1:
                interval = next(iter(gaps))
                covered = interval in {n * HOUR for n in (1, 2, 4, 6, 8)} and (
                    right is not None or end - relevant[-1] <= interval)
        return [(t, result[t]) for t in times if start <= t < end], covered

    def instrument(self, pair):
        endpoint = "/api/v5/account/instruments" if self.mode else "/api/v5/public/instruments"
        row = self.one(self.request(endpoint, {"instType": "SPOT", "instId": pair}), "现货交易规则")
        base, quote = pair.split("-")
        if (row.get("instId"), row.get("instType"), row.get("baseCcy"), row.get("quoteCcy")) != (pair, "SPOT", base, quote):
            raise UserError("OKX 返回的现货交易对与策略不一致。")
        if self.mode and row.get("state") != "live":
            raise UserError("OKX 当前未开放该现货交易对的普通交易。")
        currencies = row.get("tradeQuoteCcyList") or []
        if self.mode and currencies and (not isinstance(currencies, list) or quote not in currencies):
            raise UserError("当前账户不支持该交易对的默认计价币种，请选择其他交易对。")
        return Instrument(
            base, quote, positive(row.get("tickSz"), "价格步长"), positive(row.get("lotSz"), "数量步长"),
            positive(row.get("minSz"), "最小下单量"), decimal(row.get("maxLmtSz"), "最大委托量", ZERO),
            decimal(row.get("maxLmtAmt"), "最大委托金额", ZERO), quote if currencies else "",
        )

    def ticker(self, pair):
        row = self.one(self.request("/api/v5/market/ticker", {"instId": pair}), "盘口报价")
        if row.get("instId") != pair:
            raise UserError("OKX 报价与策略交易对不一致。")
        ticker = Ticker(timestamp(row.get("ts"), "盘口"), positive(row.get("bidPx"), "买一"),
                        positive(row.get("askPx"), "卖一"), positive(row.get("last"), "最新成交价"))
        if ticker.ask < ticker.bid:
            raise UserError("OKX 买卖盘口交叉，请等待新报价。")
        return ticker

    def price_limits(self, pair):
        row = self.one(self.request("/api/v5/public/price-limit", {"instId": pair}), "限价区间")
        if row.get("instId") != pair:
            raise UserError("OKX 限价区间与策略交易对不一致。")
        if row.get("enabled") is False:
            return None, None
        if row.get("enabled") is not True:
            raise UserError("OKX 限价区间状态未知，请稍后重试。")
        return positive(row.get("buyLmt"), "最高买价"), positive(row.get("sellLmt"), "最低卖价")

    def usd_price(self, ccy):
        if ccy == "USD":
            return Decimal(1)
        index = f"{ccy}-USD"
        row = self.one(self.request("/api/v5/market/index-tickers", {"instId": index}), "美元计价指数")
        if row.get("instId") != index:
            raise UserError("OKX 美元指数与计价币种不一致。")
        return positive(row.get("idxPx"), "美元计价指数")

    def server_time(self):
        row = self.one(self.request("/api/v5/public/time"), "OKX 服务器时间")
        return timestamp(row.get("ts"), "OKX 服务器")

    @staticmethod
    def parse_candle(row, valuation=False):
        flag = 5 if valuation else 8
        if not isinstance(row, list) or len(row) <= flag or row[flag] not in ("0", "1"):
            raise UserError("OKX K 线数据格式异常，请重试。")
        ts = timestamp(row[0], "K 线")
        try:
            o, h, l, c = [float(value) for value in row[1:5]]
        except (ValueError, TypeError) as exc:
            raise UserError("OKX K 线价格格式异常，请重试。") from exc
        if any(not isfinite(value) or not 0 < value <= 1e18 for value in (o, h, l, c)) or not l <= min(o, c) <= max(o, c) <= h:
            raise UserError("OKX K 线开高低收不一致，请重试。")
        volume = None if valuation else float(decimal(row[5], "K 线成交量"))
        return Candle(ts, o, h, l, c, volume), row[flag] == "1"

    def recent(self, pair, bar, limit=4):
        rows = self.request("/api/v5/market/candles", {"instId": pair, "bar": bar, "limit": limit})
        return sorted((self.parse_candle(row) for row in rows), key=lambda item: item[0].ts)

    def history(self, pair, bar, start, end, price="trade"):
        paths = {"trade": "history-candles", "mark": "history-mark-price-candles", "index": "history-index-candles"}
        cursor = end
        candles = {}
        while cursor > start:
            rows = self.request("/api/v5/market/" + paths[price], {
                "instId": pair, "bar": bar, "after": cursor, "limit": 300 if price == "trade" else 100,
            })
            if not rows:
                break
            page = [self.parse_candle(row, valuation=price != "trade") for row in rows]
            next_cursor = min(candle.ts for candle, _ in page)
            if next_cursor >= cursor:
                raise UserError("OKX 历史行情分页未推进，请稍后重试。")
            for candle, confirmed in page:
                if confirmed and start <= candle.ts < end:
                    candles[candle.ts] = candle
            cursor = next_cursor
            if cursor > start:
                time.sleep(0.12)
        return [candles[ts] for ts in sorted(candles)]

    def pages(self, path, params, pivot, page_limit=10):
        params = dict(params, limit=100)
        for _ in range(page_limit):
            rows = self.request(path, params)
            if any(not isinstance(row, dict) for row in rows):
                raise UserError("OKX 对账列表格式异常，请重试。")
            yield from rows
            if len(rows) < 100:
                return
            cursor = rows[-1].get(pivot)
            if not cursor or cursor == params.get("after"):
                break
            params["after"] = cursor
            time.sleep(0.22)
        raise UserError("OKX 对账分页未完成，已暂停新委托。")

    def pending(self, pair):
        params = {"instType": "SPOT"}
        if pair is not None:
            params["instId"] = pair
        return list(self.pages("/api/v5/trade/orders-pending", params, "ordId"))

    def recent_fills(self, pair):
        return self.request("/api/v5/trade/fills", {"instType": "SPOT", "instId": pair, "limit": 100})

    def order_history(self, pair, start, end, archive=False):
        endpoint = "/api/v5/trade/orders-history" + ("-archive" if archive else "")
        return self.pages(endpoint, {"instType": "SPOT", "instId": pair, "begin": start, "end": end}, "ordId")

    def fills_between(self, pair, start, end):
        return self.pages("/api/v5/trade/fills-history",
                          {"instType": "SPOT", "instId": pair, "begin": start, "end": end}, "billId")

    def fills(self, pair, remote_id):
        return list(self.pages("/api/v5/trade/fills-history",
                               {"instType": "SPOT", "instId": pair, "ordId": remote_id}, "billId"))

    def order(self, pair, client_id):
        try:
            rows = self.request("/api/v5/trade/order", {"instId": pair, "clOrdId": client_id})
        except ApiError as exc:
            if exc.code == "51603":
                return None
            raise
        return self.one(rows, "委托详情") if rows else None

    def place(self, payload, expires_at=None):
        if self.mode == "demo" and (payload.get("tdMode") != "cash" or not re.fullmatch(
                r"[A-Z0-9]{1,16}-[A-Z0-9]{1,16}", str(payload.get("instId", "")))):
            raise UserError("模拟盘联调只接受使用现有余额的普通现货委托。")
        row = self.one(self.request("/api/v5/trade/order", payload=payload, expires=True, expires_at=expires_at),
                       "下单回执")
        if row.get("sCode") != "0" or row.get("clOrdId") != payload["clOrdId"] or not row.get("ordId"):
            raise ApiError("response", "OKX 下单回执缺少订单 ID，正在查单。")
        return row["ordId"]

    def cancel(self, pair, client_id):
        row = self.one(self.request("/api/v5/trade/cancel-order",
                                    payload={"instId": pair, "clOrdId": client_id}), "撤单回执")
        if row.get("sCode") != "0" or row.get("clOrdId") != client_id:
            raise ApiError("response", "OKX 撤单回执不完整，正在查单。")
