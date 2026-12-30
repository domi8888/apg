"""Decimal lot ledger (doc section 3.4, 3.5, 13.4)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime
from decimal import Decimal
from typing import Callable

from apg.core.profit import target_sell_price
from apg.core.types import Fill, LotStatus, OrderKind, Side, TPState


@dataclass
class Lot:
    lot_id: str
    entry_order_id: str
    entry_time: datetime
    entry_price: Decimal
    entry_spacing: Decimal
    original_qty: Decimal
    remaining_qty: Decimal
    entry_fee: Decimal
    target_profit_rate: Decimal
    target_profit_amount: Decimal
    target_price: Decimal
    exit_qty: Decimal = Decimal("0")
    realized_pnl: Decimal = Decimal("0")
    status: LotStatus = LotStatus.OPEN
    level: int | None = None
    tp_state: TPState = TPState.UNQUALIFIED
    sell_price: Decimal | None = None
    high_water: Decimal | None = None
    wait_started_ts: datetime | None = None
    entry_notional: Decimal = Decimal("0")
    is_runner: bool = False
    anchor_epoch: int = 0
    is_detached: bool = False

    def recompute_target(self, tick_size: Decimal) -> None:
        if self.remaining_qty <= 0:
            self.target_profit_amount = Decimal("0")
            self.target_price = Decimal("0")
            return
        self.target_profit_amount = self.entry_price * self.remaining_qty * self.target_profit_rate
        self.target_price = target_sell_price(
            entry_price=self.entry_price,
            remaining_qty=self.remaining_qty,
            remaining_fee=self.entry_fee,
            g_rate=self.target_profit_rate,
            tick_size=tick_size,
        )

    def unrealized_pnl(self, mark_price: Decimal) -> Decimal:
        if self.remaining_qty <= 0:
            return Decimal("0")
        return self.remaining_qty * mark_price - self.remaining_qty * self.entry_price - self.entry_fee

    def to_row(self) -> dict:
        row = asdict(self)
        row["status"] = self.status.value
        row["tp_state"] = self.tp_state.value
        return row


class LotLedger:
    def __init__(self, tick_size: Decimal, lot_seq: int = 0) -> None:
        self.tick_size = tick_size
        self.lots: dict[str, Lot] = {}
        self.fills: list[Fill] = []
        self._lot_seq = lot_seq
        self._order_to_lot: dict[str, str] = {}
        self._open_ids: dict[str, None] = {}
        self._open_qty: Decimal = Decimal("0")
        self._realized: Decimal = Decimal("0")
        self.cash_costs = Decimal("0")
        self._version: int = 0

    # ------------------------------------------------------------------ entries
    def add_entry_fill(
        self,
        fill: Fill,
        target_rate: Decimal,
        is_runner: bool = False,
        anchor_epoch: int = 0,
    ) -> Lot:
        """Add/merge a buy fill into the lot keyed by entry order."""
        if fill.side is not Side.BUY or fill.kind is not OrderKind.ENTRY:
            raise ValueError("add_entry_fill requires a BUY ENTRY fill")
        if fill.qty <= 0:
            raise ValueError("fill qty must be positive")
        key = fill.order_id or fill.client_order_id
        existing_id = self._order_to_lot.get(key)
        if existing_id is not None:
            lot = self.lots[existing_id]
            new_qty = lot.original_qty + fill.qty
            new_price = (lot.entry_price * lot.remaining_qty + fill.price * fill.qty) / (lot.remaining_qty + fill.qty)
            lot.entry_price = new_price
            lot.original_qty = new_qty
            lot.remaining_qty += fill.qty
            self._open_qty += fill.qty
            lot.entry_fee += fill.fee
            lot.entry_notional += fill.price * fill.qty
            lot.recompute_target(self.tick_size)
            if lot.tp_state is TPState.ACTIVE and lot.sell_price is not None:
                lot.sell_price = max(lot.sell_price, lot.target_price)
            self.fills.append(replace(fill, lot_id=lot.lot_id))
            self._version += 1
            return lot

        self._lot_seq += 1
        lot_id = f"L{self._lot_seq:06d}"
        spacing = fill.entry_spacing if fill.entry_spacing is not None else Decimal("0")
        lot = Lot(
            lot_id=lot_id,
            entry_order_id=key,
            entry_time=fill.ts,
            entry_price=fill.price,
            entry_spacing=spacing,
            original_qty=fill.qty,
            remaining_qty=fill.qty,
            entry_fee=fill.fee,
            target_profit_rate=target_rate,
            target_profit_amount=Decimal("0"),
            target_price=Decimal("0"),
            level=fill.level,
            entry_notional=fill.price * fill.qty,
            is_runner=is_runner,
            anchor_epoch=anchor_epoch,
        )
        lot.recompute_target(self.tick_size)
        self.lots[lot_id] = lot
        self._order_to_lot[key] = lot_id
        self._open_ids[lot_id] = None
        self._open_qty += fill.qty
        self.fills.append(replace(fill, lot_id=lot.lot_id))
        self._version += 1
        return lot

    # ------------------------------------------------------------------ exits
    def apply_exit_fill(
        self,
        lot_id: str,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
        ts: datetime,
        *,
        client_order_id: str = "",
        order_id: str | None = None,
    ) -> Lot:
        if lot_id not in self.lots:
            raise KeyError(f"unknown lot_id: {lot_id}")
        lot = self.lots[lot_id]
        if qty <= 0:
            raise ValueError("exit qty must be positive")
        if qty > lot.remaining_qty:
            raise ValueError(
                f"sell qty {qty} exceeds lot {lot_id} remaining {lot.remaining_qty}"
            )
        fee_alloc = lot.entry_fee * qty / lot.remaining_qty
        realized = qty * price - qty * lot.entry_price - fee_alloc - fee
        lot.realized_pnl += realized
        self._realized += realized
        lot.exit_qty += qty
        lot.remaining_qty -= qty
        self._open_qty -= qty
        lot.entry_fee -= fee_alloc
        self.fills.append(
            Fill(
                ts=ts,
                client_order_id=client_order_id,
                order_id=order_id,
                side=Side.SELL,
                price=price,
                qty=qty,
                fee=fee,
                kind=OrderKind.EXIT,
                lot_id=lot_id,
            )
        )
        if lot.remaining_qty <= 0:
            lot.remaining_qty = Decimal("0")
            lot.entry_fee = Decimal("0")
            lot.status = LotStatus.CLOSED
            lot.tp_state = TPState.CLOSED
            lot.target_price = Decimal("0")
            lot.target_profit_amount = Decimal("0")
            lot.sell_price = None
            self._open_ids.pop(lot_id, None)
            self._order_to_lot.pop(lot.entry_order_id, None)
        else:
            lot.status = LotStatus.PARTIAL
            lot.recompute_target(self.tick_size)
            if lot.tp_state is TPState.ACTIVE:
                lot.sell_price = max(lot.sell_price or Decimal("0"), lot.target_price)
        self._version += 1
        return lot

    # ------------------------------------------------------------------ views
    def open_lots(self) -> list[Lot]:
        return [self.lots[lot_id] for lot_id in self._open_ids]

    @property
    def open_lots_qty(self) -> Decimal:
        return self._open_qty

    @property
    def realized_pnl(self) -> Decimal:
        return self._realized

    def unrealized_pnl(self, mark_price: Decimal) -> Decimal:
        total = Decimal("0")
        for lot_id in self._open_ids:
            lot = self.lots[lot_id]
            total += lot.remaining_qty * mark_price - lot.remaining_qty * lot.entry_price - lot.entry_fee
        return total

    def equity(self, initial_equity: Decimal, mark_price: Decimal) -> Decimal:
        return initial_equity + self.realized_pnl - self.cash_costs + self.unrealized_pnl(mark_price)

    def reconcile_diff(self, exchange_position_qty: Decimal) -> Decimal:
        return self.open_lots_qty - exchange_position_qty

    def is_reconciled(self, exchange_position_qty: Decimal) -> bool:
        return self.reconcile_diff(exchange_position_qty) == 0

    # ------------------------------------------------------------------ persistence
    def snapshot_rows(self) -> list[dict]:
        return [lot.to_row() for lot in self.lots.values()]

    def restore_lots(self, rows: list[dict], lot_seq: int | None = None) -> None:
        self.lots.clear()
        self._order_to_lot.clear()
        self._open_ids.clear()
        self._open_qty = Decimal("0")
        self._realized = Decimal("0")
        for row in rows:
            data = dict(row)
            data["status"] = LotStatus(data["status"])
            data["tp_state"] = TPState(data["tp_state"])
            lot = Lot(**data)
            self.lots[lot.lot_id] = lot
            if lot.remaining_qty > 0:
                self._order_to_lot[lot.entry_order_id] = lot.lot_id
                self._open_ids[lot.lot_id] = None
                self._open_qty += lot.remaining_qty
            self._realized += lot.realized_pnl
        if lot_seq is not None:
            self._lot_seq = lot_seq
        elif rows:
            self._lot_seq = max(int(lid[1:]) for lid in self.lots)
        self._version += 1
