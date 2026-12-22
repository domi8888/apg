"""Unit tests for the regime state machine."""

from __future__ import annotations

from apg.core.config import RegimeConfig
from apg.core.regime import Regime, RegimeEngine


def test_single_extreme_bar_only_goes_to_high_vol() -> None:
    engine = RegimeEngine(RegimeConfig(extreme_confirm_bars=2, min_duration_bars=3))
    assert engine.regime == Regime.RANGE

    assert engine.update(adx=None, slope=None, vol_pct=0.97) == Regime.HIGH_VOL
    assert engine.regime == Regime.HIGH_VOL

    # 连续第 2 根 extreme 才确认 EXTREME_VOL
    assert engine.update(adx=None, slope=None, vol_pct=0.96) == Regime.EXTREME_VOL
    assert engine.regime == Regime.EXTREME_VOL


def test_extreme_confirmation_requires_consecutive_bars() -> None:
    engine = RegimeEngine(RegimeConfig(extreme_confirm_bars=2, min_duration_bars=3))

    assert engine.update(None, None, 0.97) == Regime.HIGH_VOL
    # 中间一根不再是 extreme，连续计数重置
    assert engine.update(None, None, 0.5) == Regime.HIGH_VOL
    assert engine.update(None, None, 0.97) == Regime.HIGH_VOL
    assert engine.update(None, None, 0.97) == Regime.EXTREME_VOL


def test_extreme_exit_respects_min_duration() -> None:
    engine = RegimeEngine(RegimeConfig(extreme_confirm_bars=2, min_duration_bars=3))
    assert engine.update(None, None, 0.97) == Regime.HIGH_VOL
    assert engine.update(None, None, 0.97) == Regime.EXTREME_VOL

    # 进入 EXTREME 后需持续满 3 根才允许退出
    assert engine.update(None, None, 0.1) == Regime.EXTREME_VOL
    assert engine.update(None, None, 0.1) == Regime.EXTREME_VOL
    assert engine.update(None, None, 0.1) == Regime.RANGE


def test_extreme_exit_to_high_vol() -> None:
    engine = RegimeEngine(RegimeConfig(extreme_confirm_bars=2, min_duration_bars=3))
    assert engine.update(None, None, 0.97) == Regime.HIGH_VOL
    assert engine.update(None, None, 0.97) == Regime.EXTREME_VOL

    assert engine.update(None, None, 0.85) == Regime.EXTREME_VOL
    assert engine.update(None, None, 0.85) == Regime.EXTREME_VOL
    assert engine.update(None, None, 0.85) == Regime.HIGH_VOL


def test_trend_entry_and_hysteresis() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=1))

    # adx >= 25 且 slope >= 0.15 进入 UP_TREND
    assert engine.update(adx=30.0, slope=0.2, vol_pct=0.1) == Regime.UP_TREND
    # ADX 在 exit(20) 与 enter(25) 之间，slope 仍高于 exit -> 保持
    assert engine.update(adx=22.0, slope=0.1, vol_pct=0.1) == Regime.UP_TREND
    assert engine.update(adx=21.0, slope=0.06, vol_pct=0.1) == Regime.UP_TREND
    # ADX 跌到 exit 阈值（不满足 > 20）-> 回 RANGE
    assert engine.update(adx=20.0, slope=0.1, vol_pct=0.1) == Regime.RANGE


def test_trend_entry_thresholds_are_inclusive() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=1))
    assert engine.update(adx=26.0, slope=0.1, vol_pct=0.1) == Regime.RANGE
    assert engine.update(adx=24.0, slope=0.5, vol_pct=0.1) == Regime.RANGE
    assert engine.update(adx=25.0, slope=0.15, vol_pct=0.1) == Regime.UP_TREND


def test_down_trend_hysteresis() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=1))
    assert engine.update(adx=30.0, slope=-0.2, vol_pct=0.1) == Regime.DOWN_TREND
    assert engine.update(adx=22.0, slope=-0.1, vol_pct=0.1) == Regime.DOWN_TREND
    assert engine.update(adx=19.0, slope=-0.1, vol_pct=0.1) == Regime.RANGE


def test_min_duration_blocks_rapid_switching() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=3))

    # RANGE 先持续满 3 根，第 3 根才切到 UP_TREND
    assert engine.update(30.0, 0.2, 0.1) == Regime.RANGE
    assert engine.update(30.0, 0.2, 0.1) == Regime.RANGE
    assert engine.update(30.0, 0.2, 0.1) == Regime.UP_TREND

    # 刚进入 UP_TREND，3 根内不允许切走
    assert engine.update(30.0, -0.2, 0.1) == Regime.UP_TREND
    assert engine.update(30.0, -0.2, 0.1) == Regime.UP_TREND
    assert engine.update(30.0, -0.2, 0.1) == Regime.DOWN_TREND

    # 刚进入 DOWN_TREND，同样 3 根内不允许切回
    assert engine.update(30.0, 0.2, 0.1) == Regime.DOWN_TREND
    assert engine.update(30.0, 0.2, 0.1) == Regime.DOWN_TREND
    assert engine.update(30.0, 0.2, 0.1) == Regime.UP_TREND


def test_extreme_protection_overrides_min_duration() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=3, extreme_confirm_bars=2))
    # 第一根 extreme 直接切 HIGH_VOL，不受 min_duration 约束
    assert engine.update(None, None, 0.97) == Regime.HIGH_VOL
    # HIGH_VOL 仅持续 1 根也允许升级到 EXTREME_VOL
    assert engine.update(None, None, 0.97) == Regime.EXTREME_VOL


def test_high_vol_takes_priority_over_trend() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=1))
    assert engine.update(adx=40.0, slope=0.5, vol_pct=0.85) == Regime.HIGH_VOL


def test_insufficient_data_defaults_to_range() -> None:
    engine = RegimeEngine(RegimeConfig(min_duration_bars=1))
    assert engine.update(None, None, None) == Regime.RANGE
    assert engine.update(None, None, 0.5) == Regime.RANGE
    # vol_pct 缺失但 adx/slope 足够时仍可判趋势
    assert engine.update(30.0, 0.2, None) == Regime.UP_TREND


def test_factor_mapping() -> None:
    cfg = RegimeConfig(
        spacing_factor_range=1.0,
        spacing_factor_up=1.2,
        spacing_factor_down=1.3,
        spacing_factor_high_vol=1.5,
        spacing_factor_extreme=2.0,
        buy_factor_range=1.0,
        buy_factor_up=0.5,
        buy_factor_down=0.4,
        buy_factor_high_vol=0.3,
        buy_factor_extreme=0.0,
    )
    engine = RegimeEngine(cfg)

    assert engine.spacing_factor(Regime.RANGE) == 1.0
    assert engine.spacing_factor(Regime.UP_TREND) == 1.2
    assert engine.spacing_factor(Regime.DOWN_TREND) == 1.3
    assert engine.spacing_factor(Regime.HIGH_VOL) == 1.5
    assert engine.spacing_factor(Regime.EXTREME_VOL) == 2.0

    assert engine.buy_factor(Regime.RANGE) == 1.0
    assert engine.buy_factor(Regime.UP_TREND) == 0.5
    assert engine.buy_factor(Regime.DOWN_TREND) == 0.4
    assert engine.buy_factor(Regime.HIGH_VOL) == 0.3
    assert engine.buy_factor(Regime.EXTREME_VOL) == 0.0

    # 不传参数时取当前状态
    assert engine.spacing_factor() == 1.0
    assert engine.buy_factor() == 1.0

    engine.update(None, None, 0.97)  # RANGE -> HIGH_VOL
    assert engine.regime == Regime.HIGH_VOL
    assert engine.spacing_factor() == 1.5
    assert engine.buy_factor() == 0.3


def test_regime_enum_values() -> None:
    assert Regime.RANGE == "RANGE"
    assert Regime.UP_TREND == "UP_TREND"
    assert Regime.DOWN_TREND == "DOWN_TREND"
    assert Regime.HIGH_VOL == "HIGH_VOL"
    assert Regime.EXTREME_VOL == "EXTREME_VOL"
