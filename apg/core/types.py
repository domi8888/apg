"""Shared data types and Decimal helpers for APG."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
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


@dataclass(frozen=True)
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


@dataclass(frozen=True)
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


def to_decimal(value: object) -> Decimal:
    """Convert float/int/str to Decimal without binary-float noise."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    return Decimal(str(value))


def quantize_down(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def quantize_up(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_UP) * step


def quantize_nearest(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_HALF_UP) * step
