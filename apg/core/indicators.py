"""Incremental technical indicators (pure standard library, internal float)."""

from __future__ import annotations

import bisect
import math
from collections import deque


class ATR:
    """Wilder ATR. Returns None until ``period`` bars have been fed."""

    def __init__(self, period: int = 14) -> None:
        if period <= 0:
            raise ValueError("period must be > 0")
        self._period = period
        self._prev_close: float | None = None
        self._trs: list[float] = []
        self._atr: float | None = None

    def update(self, high: float, low: float, close: float) -> float | None:
        if self._prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self._prev_close), abs(low - self._prev_close))
        self._prev_close = close

        if self._atr is None:
            self._trs.append(tr)
            if len(self._trs) < self._period:
                return None
            self._atr = sum(self._trs) / self._period
            return self._atr

        self._atr = (self._atr * (self._period - 1) + tr) / self._period
        return self._atr

    @property
    def initialized(self) -> bool:
        return self._atr is not None

    @property
    def value(self) -> float | None:
        return self._atr


class EWMAVolatility:
    """EWMA variance of log returns; returns per-bar sigma from the 2nd close."""

    def __init__(self, lam: float = 0.94) -> None:
        if not (0.0 < lam < 1.0):
            raise ValueError("lam must be in (0, 1)")
        self._lam = lam
        self._prev_close: float | None = None
        self._variance: float | None = None
        self._sigma: float | None = None

    def update(self, close: float) -> float | None:
        if self._prev_close is None:
            self._prev_close = close
            return None

        r = math.log(close / self._prev_close)
        self._prev_close = close
        if self._variance is None:
            self._variance = r * r
        else:
            self._variance = self._lam * self._variance + (1.0 - self._lam) * r * r
        self._sigma = math.sqrt(self._variance)
        return self._sigma

    @property
    def initialized(self) -> bool:
        return self._sigma is not None

    @property
    def value(self) -> float | None:
        return self._sigma

    @property
    def variance(self) -> float | None:
        return self._variance


class VolPercentile:
    """Rolling percentile rank of the latest value over the last ``window`` samples.

    Uses a sorted list + bisect so each update is O(log n) for the rank query and
    O(n) memmove for insertion (C-level), instead of an O(n) Python scan.
    """

    def __init__(self, window: int = 8640) -> None:
        if window <= 0:
            raise ValueError("window must be > 0")
        self._window = window
        self._samples: deque[float] = deque()
        self._sorted: list[float] = []
        self._value: float | None = None

    def update(self, value: float) -> float | None:
        if len(self._samples) == self._window:
            old = self._samples.popleft()
            idx = bisect.bisect_left(self._sorted, old)
            if idx < len(self._sorted):
                self._sorted.pop(idx)
        self._samples.append(value)
        bisect.insort(self._sorted, value)
        n = len(self._samples)
        if n < 2:
            self._value = None
            return None
        count = bisect.bisect_right(self._sorted, value)
        self._value = count / n
        return self._value

    @property
    def initialized(self) -> bool:
        return self._value is not None

    @property
    def value(self) -> float | None:
        return self._value


class EMA:
    """Standard EMA: alpha = 2 / (period + 1)."""

    def __init__(self, period: int) -> None:
        if period <= 0:
            raise ValueError("period must be > 0")
        self._period = period
        self._alpha = 2.0 / (period + 1)
        self._ema: float | None = None
        self._count = 0

    def update(self, value: float) -> float | None:
        if self._ema is None:
            self._ema = value
        else:
            self._ema = self._alpha * value + (1.0 - self._alpha) * self._ema
        self._count += 1
        return self._ema

    @property
    def initialized(self) -> bool:
        return self._count >= self._period

    @property
    def value(self) -> float | None:
        return self._ema


class ADX:
    """Wilder ADX with +DI / -DI. Ready after about 2 * period bars."""

    def __init__(self, period: int = 14) -> None:
        if period <= 0:
            raise ValueError("period must be > 0")
        self._period = period
        self._prev_high: float | None = None
        self._prev_low: float | None = None
        self._prev_close: float | None = None

        self._tr_sum = 0.0
        self._plus_dm_sum = 0.0
        self._minus_dm_sum = 0.0
        self._seed_count = 0
        self._seeded = False

        self._dx_values: list[float] = []
        self._plus_di: float | None = None
        self._minus_di: float | None = None
        self._adx: float | None = None

    def update(self, high: float, low: float, close: float) -> float | None:
        if self._prev_high is None:
            tr = high - low
            plus_dm = 0.0
            minus_dm = 0.0
        else:
            tr = max(high - low, abs(high - self._prev_close), abs(low - self._prev_close))
            up_move = high - self._prev_high
            down_move = self._prev_low - low
            plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
            minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0

        self._prev_high = high
        self._prev_low = low
        self._prev_close = close

        if not self._seeded:
            self._tr_sum += tr
            self._plus_dm_sum += plus_dm
            self._minus_dm_sum += minus_dm
            self._seed_count += 1
            if self._seed_count < self._period:
                return None
            self._seeded = True
        else:
            p = self._period
            self._tr_sum = self._tr_sum - self._tr_sum / p + tr
            self._plus_dm_sum = self._plus_dm_sum - self._plus_dm_sum / p + plus_dm
            self._minus_dm_sum = self._minus_dm_sum - self._minus_dm_sum / p + minus_dm

        if self._tr_sum > 0.0:
            plus_di = 100.0 * self._plus_dm_sum / self._tr_sum
            minus_di = 100.0 * self._minus_dm_sum / self._tr_sum
        else:
            plus_di = 0.0
            minus_di = 0.0
        self._plus_di = plus_di
        self._minus_di = minus_di

        di_sum = plus_di + minus_di
        dx = 100.0 * abs(plus_di - minus_di) / di_sum if di_sum > 0.0 else 0.0

        if self._adx is None:
            self._dx_values.append(dx)
            if len(self._dx_values) < self._period:
                return None
            self._adx = sum(self._dx_values) / self._period
        else:
            self._adx = (self._adx * (self._period - 1) + dx) / self._period

        return self._adx

    @property
    def initialized(self) -> bool:
        return self._adx is not None

    @property
    def value(self) -> float | None:
        return self._adx

    @property
    def plus_di(self) -> float | None:
        return self._plus_di

    @property
    def minus_di(self) -> float | None:
        return self._minus_di
