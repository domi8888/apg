"""Shared data types and Decimal helpers for APG."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal, InvalidOperation
from enum import Enum


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderKind(str, Enum):
    ENTRY = "ENTRY"
    EXIT = "EXIT"


class OrderStatus(str, Enum):
    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNKNOWN = "UNKNOWN"


class LotStatus(str, Enum):
    OPEN = "OPEN"
    PARTIAL = "PARTIAL"
    CLOSED = "CLOSED"


class TPState(str, Enum):
    UNQUALIFIED = "UNQUALIFIED"
    WAIT_PULLBACK = "WAIT_PULLBACK"
    ACTIVE = "ACTIVE"
    CLOSED = "CLOSED"


class RiskState(str, Enum):
    NORMAL = "NORMAL"
    WARNING = "WARNING"
    HIGH_RISK = "HIGH_RISK"
    EMERGENCY = "EMERGENCY"


@dataclass(frozen=True, slots=True)
class Bar:
    """OHLCV bar. Timestamps are UTC; ts is the bar open time."""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def ts_ms(self) -> int:
        return int(self.ts.timestamp() * 1000)


@dataclass(frozen=True, slots=True)
class Fill:
    ts: datetime
    client_order_id: str
    side: Side
    price: Decimal
    qty: Decimal
    fee: Decimal = Decimal("0")
    kind: OrderKind = OrderKind.ENTRY
    level: int | None = None
    lot_id: str | None = None
    entry_spacing: Decimal | None = None
    order_id: str | None = None


_POW10_CACHE: dict[tuple[Decimal, int], bool] = {}


def to_decimal(value: object) -> Decimal:
    """Convert float/int/str to Decimal without binary-float noise."""
    t = type(value)
    if t is Decimal:
        return value  # type: ignore[return-value]
    if t is int:
        return Decimal(value)  # type: ignore[arg-type]
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    return Decimal(str(value))


def _is_power_of_ten_step(step: Decimal) -> bool:
    # Decimal equality ignores trailing zeros, quantize() does not.
    key = (step, step.as_tuple().exponent)
    cached = _POW10_CACHE.get(key)
    if cached is not None:
        return cached
    t = step.as_tuple()
    res = (not t.sign) and t.digits == (1,) and isinstance(t.exponent, int) and t.exponent <= 0
    if len(_POW10_CACHE) < 1024:
        _POW10_CACHE[key] = res
    return res


def quantize_down(value: Decimal, step: Decimal) -> Decimal:
    if _is_power_of_ten_step(step):
        try:
            return value.quantize(step, rounding=ROUND_DOWN)
        except InvalidOperation:
            pass
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def quantize_up(value: Decimal, step: Decimal) -> Decimal:
    if _is_power_of_ten_step(step):
        try:
            return value.quantize(step, rounding=ROUND_UP)
        except InvalidOperation:
            pass
    return (value / step).to_integral_value(rounding=ROUND_UP) * step


def quantize_nearest(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_HALF_UP) * step
