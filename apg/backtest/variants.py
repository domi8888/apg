"""Generic backtest variant definitions for the framework comparison table.

Only framework-level baseline variants live here. Tuned strategy presets are
private and loaded from external JSON configs via ``--config``.
"""

from __future__ import annotations

from apg.core.config import APGConfig, RegimeConfig


def _copy(cfg: APGConfig) -> APGConfig:
    return cfg.model_copy(deep=True)


def _flat_regime() -> RegimeConfig:
    return RegimeConfig(
        spacing_factor_range=1.0,
        spacing_factor_up=1.0,
        spacing_factor_down=1.0,
        spacing_factor_high_vol=1.0,
        spacing_factor_extreme=1.0,
        buy_factor_range=1.0,
        buy_factor_up=1.0,
        buy_factor_down=1.0,
        buy_factor_high_vol=1.0,
        buy_factor_extreme=1.0,
    )


def make_variant(name: str, base: APGConfig) -> APGConfig:
    """Return a deep-copied config for the named generic variant."""
    cfg = _copy(base)

    if name == "apg_full":
        return cfg

    if name == "fixed_grid":
        # Fixed spacing, fixed take-profit grid
        cfg.grid.fixed_delta_pct = 0.005
        cfg.grid.anchor_policy = "rolling"
        cfg.grid.inventory_decay = False
        cfg.regime = _flat_regime()
        cfg.profit.k_a = 0.0
        cfg.profit.k_sigma = 0.0
        cfg.profit.g_min = 0.005
        cfg.profit.g_max = 0.005
        cfg.fill_rate.enabled = False
        cfg.sell_delay.enabled = False
        return cfg

    if name == "atr_grid":
        # ATR dynamic spacing + fixed take-profit, no regime / inventory / fill-rate control
        cfg.grid.anchor_policy = "rolling"
        cfg.grid.inventory_decay = False
        cfg.regime = _flat_regime()
        cfg.profit.k_a = 0.0
        cfg.profit.k_sigma = 0.0
        cfg.profit.g_min = 0.005
        cfg.profit.g_max = 0.005
        cfg.fill_rate.enabled = False
        cfg.sell_delay.enabled = False
        return cfg

    if name == "atr_ewma":
        # ATR dynamic grid + EWMA dynamic profit target
        cfg.grid.anchor_policy = "rolling"
        cfg.grid.inventory_decay = False
        cfg.regime = _flat_regime()
        cfg.profit.k_sigma = 0.2
        cfg.fill_rate.enabled = False
        cfg.sell_delay.enabled = False
        return cfg

    if name == "apg_regime":
        # + regime control (spacing / buy factors)
        cfg.grid.anchor_policy = "rolling"
        cfg.grid.inventory_decay = False
        cfg.fill_rate.enabled = False
        cfg.sell_delay.enabled = False
        return cfg

    if name == "apg_inventory":
        # + inventory decay + fill_anchor re-anchoring
        cfg.fill_rate.enabled = False
        cfg.sell_delay.enabled = False
        return cfg

    if name == "apg_no_fillrate":
        cfg.fill_rate.enabled = False
        return cfg

    if name == "apg_no_sell_delay":
        cfg.sell_delay.enabled = False
        return cfg

    raise ValueError(f"unknown variant: {name}")


VARIANT_ORDER = [
    "fixed_grid",
    "atr_grid",
    "atr_ewma",
    "apg_regime",
    "apg_inventory",
    "apg_no_fillrate",
    "apg_no_sell_delay",
    "apg_full",
]
