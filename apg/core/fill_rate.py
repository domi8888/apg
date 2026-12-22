"""Adaptive Fill Rate Controller (doc section 6.6, 13.5)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from apg.core.config import FillRateConfig


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


@dataclass
class FillRateRecord:
    ts: datetime
    f_target: float
    f_actual: float
    eta: float
    c_min: float
    c_max: float
    factor_before: float
    factor_after: float
    spacing_before: float
    spacing_after: float
    window_fills: int
    reason: str


class FillRateController:
    def __init__(self, config: FillRateConfig) -> None:
        self.config = config
        self.factor: float = 1.0
        self.last_adjust_ts: datetime | None = None
        self._first_seen_ts: datetime | None = None
        self.history: list[FillRateRecord] = []

    def count_fills(self, now: datetime, fill_timestamps: list[datetime]) -> int:
        window_start = now - timedelta(minutes=self.config.window_minutes)
        return sum(1 for ts in fill_timestamps if window_start < ts <= now)

    def update(
        self,
        now: datetime,
        fill_timestamps: list[datetime],
        delta_base: float,
        regime_factor: float,
        delta_min: float,
        delta_max: float,
        profit_at_spacing: Callable[[float], float],
        min_profit_floor_rate: float,
        inventory_utilization: float = 0.0,
    ) -> float:
        cfg = self.config
        if not cfg.enabled:
            self.factor = 1.0
            return self.factor

        if self._first_seen_ts is None:
            self._first_seen_ts = now

        window_fills = self.count_fills(now, fill_timestamps)
        actual_freq = window_fills * 60.0 / cfg.window_minutes

        if window_fills < cfg.min_sample:
            if not cfg.allow_low_fill_tighten:
                return self.factor
            # 需要至少运行满一个观测窗，且实际频率低于目标才允许收紧（绝不在小样本时扩距）
            if (now - self._first_seen_ts) < timedelta(minutes=cfg.window_minutes):
                return self.factor
            if actual_freq >= cfg.f_target_per_hour:
                return self.factor

        if self.last_adjust_ts is not None:
            if now - self.last_adjust_ts < timedelta(minutes=cfg.cooldown_minutes):
                return self.factor

        if actual_freq <= 0.0:
            raw_factor = cfg.c_min
        else:
            ratio = actual_freq / cfg.f_target_per_hour
            raw_factor = _clamp(ratio ** cfg.eta, cfg.c_min, cfg.c_max)

        prev_factor = self.factor
        prev_spacing = _clamp(delta_base * prev_factor * regime_factor, delta_min, delta_max)
        desired_spacing = _clamp(delta_base * raw_factor * regime_factor, delta_min, delta_max)

        if desired_spacing < prev_spacing:
            step = cfg.tighten_step
            reason = "tighten"
        elif desired_spacing > prev_spacing:
            step = cfg.expand_step
            if inventory_utilization >= cfg.hot_inventory_utilization:
                step *= cfg.hot_expand_multiplier
                reason = "expand_hot_inventory"
            else:
                reason = "expand"
        else:
            return self.factor

        candidate = _clamp(raw_factor, prev_factor * (1.0 - step), prev_factor * (1.0 + step))
        candidate = _clamp(candidate, cfg.c_min, cfg.c_max)
        candidate_spacing = _clamp(delta_base * candidate * regime_factor, delta_min, delta_max)

        # 净收益底线：收紧后预期单笔利润不得低于最低利润要求
        if candidate_spacing < prev_spacing:
            if profit_at_spacing(candidate_spacing) < min_profit_floor_rate:
                candidate = prev_factor
                candidate_spacing = prev_spacing
                reason = "blocked_profit_floor"

        if abs(candidate - prev_factor) < 1e-12:
            return self.factor

        self.factor = candidate
        self.last_adjust_ts = now
        self.history.append(
            FillRateRecord(
                ts=now,
                f_target=cfg.f_target_per_hour,
                f_actual=actual_freq,
                eta=cfg.eta,
                c_min=cfg.c_min,
                c_max=cfg.c_max,
                factor_before=prev_factor,
                factor_after=candidate,
                spacing_before=prev_spacing,
                spacing_after=candidate_spacing,
                window_fills=window_fills,
                reason=reason,
            )
        )
        return self.factor

    def reset(self) -> None:
        self.factor = 1.0
        self.last_adjust_ts = None
        self._first_seen_ts = None
        self.history.clear()
