"""Dynamic profit target model (doc section 7)."""

from __future__ import annotations

import math
from decimal import Decimal

from apg.core.config import ProfitConfig
from apg.core.types import quantize_up, to_decimal


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def compute_target_rate(
    atr_ratio: float,
    sigma_per_bar: float,
    config: ProfitConfig,
) -> Decimal:
    """g_t = Clamp(g_min, g_max, k_A * ATR/S + k_sigma * sigma_H)."""
    sigma_h = sigma_per_bar * math.sqrt(config.holding_horizon_bars)
    raw = config.k_a * atr_ratio + config.k_sigma * sigma_h
    g = _clamp(raw, config.g_min, config.g_max)
    return to_decimal(g)


def apply_spacing_coupling(
    g_rate: Decimal,
    delta_entry: Decimal,
    entry_price: Decimal,
    config: ProfitConfig,
) -> Decimal:
    """g_t <= delta_entry / entry_price - cost_buffer."""
    if entry_price <= 0:
        return Decimal("0")
    mult = to_decimal(config.tp_spacing_mult)
    cap = mult * delta_entry / entry_price - to_decimal(config.cost_buffer)
    if cap <= 0:
        return Decimal("0")
    return min(g_rate, cap)


def target_sell_price(
    entry_price: Decimal,
    remaining_qty: Decimal,
    remaining_fee: Decimal,
    g_rate: Decimal,
    tick_size: Decimal,
) -> Decimal:
    """P_exit = P_entry + (F_entry_remaining + Target_Profit_remaining) / q, rounded up to tick."""
    if remaining_qty <= 0:
        return Decimal("0")
    target_profit = entry_price * remaining_qty * g_rate
    raw = entry_price + (remaining_fee + target_profit) / remaining_qty
    return quantize_up(raw, tick_size)


def profit_rate_for_spacing(
    spacing: float,
    price: float,
    k_atr: float,
    config: ProfitConfig,
) -> float:
    """Expected target profit rate if a lot were opened at this spacing.

    Used by the fill-rate controller's net-profit floor check.
    """
    if price <= 0 or k_atr <= 0:
        return 0.0
    atr_ratio = spacing / (k_atr * price)
    g = _clamp(config.k_a * atr_ratio, config.g_min, config.g_max)
    cap = spacing / price - config.cost_buffer
    return max(0.0, min(g, cap))
