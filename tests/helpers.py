"""Shared test helpers (generic test configuration, not a tuned strategy)."""

from __future__ import annotations

from decimal import Decimal

from apg.core.config import APGConfig


def make_test_config() -> APGConfig:
    """Return a minimal generic config used as a base for unit tests."""
    cfg = APGConfig(strategy_id="test-strategy", initial_equity=Decimal("6000"))
    cfg.instrument.leverage = 1
    cfg.instrument.maker_fee_rate = Decimal("0")
    cfg.instrument.taker_fee_rate = Decimal("0")
    cfg.grid.adaptive_unified_enabled = True
    cfg.grid.anchor_policy = "ema_band_lower"
    cfg.grid.w_grid_max = 1.0
    cfg.grid.min_order_notional_floor = True
    cfg.profit.dynamic_profit_enabled = True
    cfg.fill_rate.enabled = False
    cfg.sell_delay.enabled = False
    return cfg
