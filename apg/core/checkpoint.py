"""Trading state that cannot be reconstructed by replaying indicator bars."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from apg.core.strategy import StrategyCore


class TradingCheckpoint(BaseModel):
    version: Literal[1]
    anchor_epoch: int
    last_anchor_down_ts: datetime | None
    last_reanchor_ts: datetime | None
    peak_equity: Decimal
    shave_pool: Decimal
    lot_funding: dict[str, Decimal]
    derisk_active: bool
    derisk_bear_hours: float
    derisk_last_eval_ts: datetime | None
    last_derisk_fill_ts: datetime | None
    derisk_lot_prices: dict[str, Decimal]
    guard_active: bool
    guard_dir: int
    guard_extreme: float | None
    guard_started: datetime | None
    guard_last_extreme_ts: datetime | None
    rearm_allowance: int | None
    entry_slots: set[int]
    deep_entry_levels: set[int]
    tp_slots: dict[str, None]
    last_delta_update_ts: datetime | None
    delta: Decimal | None
    fill_factor: float
    fill_adjust_ts: datetime | None
    fill_first_seen: datetime | None

    @classmethod
    def capture(cls, core: StrategyCore) -> TradingCheckpoint:
        return cls(
            version=1,
            anchor_epoch=core._anchor_epoch,
            last_anchor_down_ts=core._last_anchor_down_ts,
            last_reanchor_ts=core._last_reanchor_ts,
            peak_equity=core._peak_equity,
            shave_pool=core._shave_pool,
            lot_funding=core._lot_funding,
            derisk_active=core._derisk_active,
            derisk_bear_hours=core._derisk_bear_hours,
            derisk_last_eval_ts=core._derisk_last_eval_ts,
            last_derisk_fill_ts=core._last_derisk_fill_ts,
            derisk_lot_prices=core._derisk_lot_prices,
            guard_active=core._guard_active,
            guard_dir=core._guard_dir,
            guard_extreme=core._guard_extreme,
            guard_started=core._guard_started,
            guard_last_extreme_ts=core._guard_last_extreme_ts,
            rearm_allowance=core._rearm_allowance,
            entry_slots=core._entry_slots,
            deep_entry_levels=core._deep_entry_levels,
            tp_slots=core._tp_slots,
            last_delta_update_ts=core._last_delta_update_ts,
            delta=core.delta,
            fill_factor=core.fill_rate.factor,
            fill_adjust_ts=core.fill_rate.last_adjust_ts,
            fill_first_seen=core.fill_rate._first_seen_ts,
        )

    def restore(self, core: StrategyCore, *, same_config: bool) -> None:
        core._anchor_epoch = self.anchor_epoch
        core._last_anchor_down_ts = self.last_anchor_down_ts
        core._last_reanchor_ts = self.last_reanchor_ts
        core._peak_equity = self.peak_equity
        core._shave_pool = self.shave_pool
        core._lot_funding = self.lot_funding.copy()
        core._last_derisk_fill_ts = self.last_derisk_fill_ts
        if not same_config:
            return
        core._derisk_active = self.derisk_active
        core._derisk_bear_hours = self.derisk_bear_hours
        core._derisk_last_eval_ts = self.derisk_last_eval_ts
        core._derisk_lot_prices = self.derisk_lot_prices.copy()
        core._guard_active = self.guard_active
        core._guard_dir = self.guard_dir
        core._guard_extreme = self.guard_extreme
        core._guard_started = self.guard_started
        core._guard_last_extreme_ts = self.guard_last_extreme_ts
        core._rearm_allowance = self.rearm_allowance
        core._entry_slots = self.entry_slots.copy()
        core._deep_entry_levels = self.deep_entry_levels.copy()
        core._tp_slots = self.tp_slots.copy()
        if self.delta is not None:
            core.delta = self.delta
            core._last_delta_update_ts = self.last_delta_update_ts
        core.fill_rate.factor = self.fill_factor
        core.fill_rate.last_adjust_ts = self.fill_adjust_ts
        core.fill_rate._first_seen_ts = self.fill_first_seen
