"""Price and quantity rules shared by spot execution and simulation."""

from decimal import Decimal, ROUND_FLOOR
import re

from .okx import ZERO, wire
from .strategy import UserError

LIMIT_KEYS = {"max_order": "单笔下单金额上限", "max_position": "最大仓位", "daily_loss": "日内亏损上限"}
PRICE_BUFFER = Decimal("0.0025")
FEE_RESERVE = Decimal("0.005")


def read_limits(raw, optional=False):
    result = {}
    for key, label in LIMIT_KEYS.items():
        value = str(raw.get(key, "")).strip()
        if optional and not value:
            continue
        if not re.fullmatch(r"[0-9]{1,11}(?:\.[0-9]{1,8})?", value) or not ZERO < Decimal(value) <= Decimal(10**10):
            raise UserError(f"{label}需要大于 0、最多 8 位小数，并且不超过 100 亿。")
        result[key] = wire(Decimal(value).normalize())
    return result


def quantum(value, step, rounding=ROUND_FLOOR):
    return (value / step).to_integral_value(rounding=rounding) * step


def buy_budget(available, size_pct, order_limit, position_room, fee=FEE_RESERVE):
    return min(available / (1 + fee), available * size_pct / 100, order_limit, position_room)
