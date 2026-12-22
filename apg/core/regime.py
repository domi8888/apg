"""Market regime state machine driven by ADX, slope and volatility percentile."""

from __future__ import annotations

from enum import Enum

from apg.core.config import RegimeConfig


class Regime(str, Enum):
    RANGE = "RANGE"
    UP_TREND = "UP_TREND"
    DOWN_TREND = "DOWN_TREND"
    HIGH_VOL = "HIGH_VOL"
    EXTREME_VOL = "EXTREME_VOL"


class RegimeEngine:
    """Classify each bar into a regime with hysteresis, min duration and extreme confirmation."""

    def __init__(self, config: RegimeConfig | None = None) -> None:
        self._config = config if config is not None else RegimeConfig()
        self._regime = Regime.RANGE
        self._bars_in_regime = 0
        self._extreme_streak = 0

    @property
    def regime(self) -> Regime:
        return self._regime

    def _classify(self, adx: float | None, slope: float | None, vol_pct: float | None) -> Regime:
        cfg = self._config
        if vol_pct is not None:
            if vol_pct >= cfg.vol_extreme_pct:
                return Regime.EXTREME_VOL
            if vol_pct >= cfg.vol_high_pct:
                return Regime.HIGH_VOL

        if adx is not None and slope is not None:
            if adx >= cfg.adx_trend_enter and slope >= cfg.slope_enter:
                return Regime.UP_TREND
            if adx >= cfg.adx_trend_enter and slope <= -cfg.slope_enter:
                return Regime.DOWN_TREND
            # 退出趋势用更宽松的阈值，形成滞回
            if self._regime == Regime.UP_TREND and adx > cfg.adx_trend_exit and slope > cfg.slope_exit:
                return Regime.UP_TREND
            if self._regime == Regime.DOWN_TREND and adx > cfg.adx_trend_exit and slope < -cfg.slope_exit:
                return Regime.DOWN_TREND

        return Regime.RANGE

    def update(self, adx: float | None, slope: float | None, vol_pct: float | None) -> Regime:
        cfg = self._config
        raw = self._classify(adx, slope, vol_pct)

        if raw == Regime.EXTREME_VOL:
            self._extreme_streak += 1
        else:
            self._extreme_streak = 0

        # 当前状态若保持到本根，已持续的根数
        self._bars_in_regime += 1

        target = self._regime
        if self._regime == Regime.EXTREME_VOL:
            # 退出 EXTREME_VOL 需满足最短持续，且 raw 不再是 EXTREME_VOL
            if raw != Regime.EXTREME_VOL and self._bars_in_regime >= cfg.min_duration_bars:
                target = raw
                if target == Regime.RANGE and vol_pct is not None and vol_pct >= cfg.vol_high_pct:
                    target = Regime.HIGH_VOL
        elif raw == Regime.EXTREME_VOL:
            # 极端保护优先于 min_duration：先到 HIGH_VOL，连续确认后再升级
            if self._regime != Regime.HIGH_VOL:
                target = Regime.HIGH_VOL
            elif self._extreme_streak >= cfg.extreme_confirm_bars:
                target = Regime.EXTREME_VOL
        elif raw != self._regime and self._bars_in_regime >= cfg.min_duration_bars:
            target = raw

        if target != self._regime:
            self._regime = target
            self._bars_in_regime = 0

        return self._regime

    def spacing_factor(self, regime: Regime | None = None) -> float:
        r = self._regime if regime is None else regime
        cfg = self._config
        if r == Regime.RANGE:
            return cfg.spacing_factor_range
        if r == Regime.UP_TREND:
            return cfg.spacing_factor_up
        if r == Regime.DOWN_TREND:
            return cfg.spacing_factor_down
        if r == Regime.HIGH_VOL:
            return cfg.spacing_factor_high_vol
        if r == Regime.EXTREME_VOL:
            return cfg.spacing_factor_extreme
        raise ValueError(f"unknown regime: {r!r}")

    def buy_factor(self, regime: Regime | None = None) -> float:
        r = self._regime if regime is None else regime
        cfg = self._config
        if r == Regime.RANGE:
            return cfg.buy_factor_range
        if r == Regime.UP_TREND:
            return cfg.buy_factor_up
        if r == Regime.DOWN_TREND:
            return cfg.buy_factor_down
        if r == Regime.HIGH_VOL:
            return cfg.buy_factor_high_vol
        if r == Regime.EXTREME_VOL:
            return cfg.buy_factor_extreme
        raise ValueError(f"unknown regime: {r!r}")
