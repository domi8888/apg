"""Unit tests for incremental indicators."""

from __future__ import annotations

import math

import pytest

from apg.core.indicators import ADX, ATR, EMA, EWMAVolatility, VolPercentile


def test_atr_wilder_hand_calculated() -> None:
    atr = ATR(period=3)
    assert atr.value is None
    assert atr.initialized is False

    bars = [
        (10.0, 8.0, 9.0),    # TR = 2 (first bar: H - L)
        (11.0, 9.0, 10.0),   # TR = max(2, 2, 0) = 2
        (12.0, 10.0, 11.0),  # TR = max(2, 2, 1) = 2
        (14.0, 11.0, 13.0),  # TR = max(3, 3, 1) = 3
        (13.0, 9.0, 10.0),   # TR = max(4, 0, 4) = 4
    ]

    assert atr.update(*bars[0]) is None
    assert atr.initialized is False
    assert atr.update(*bars[1]) is None
    assert atr.initialized is False

    # Seed ATR = (2 + 2 + 2) / 3
    assert atr.update(*bars[2]) == pytest.approx(2.0, abs=1e-9)
    assert atr.initialized is True
    assert atr.value == pytest.approx(2.0, abs=1e-9)

    # ATR = (2 * 2 + 3) / 3 = 7 / 3
    assert atr.update(*bars[3]) == pytest.approx(7.0 / 3.0, abs=1e-9)
    assert atr.value == pytest.approx(7.0 / 3.0, abs=1e-9)

    # ATR = (7/3 * 2 + 4) / 3 = 26 / 9
    assert atr.update(*bars[4]) == pytest.approx(26.0 / 9.0, abs=1e-9)


def test_atr_constant_price_is_zero() -> None:
    atr = ATR(period=3)
    for _ in range(5):
        result = atr.update(100.0, 100.0, 100.0)
    assert atr.initialized is True
    assert result == pytest.approx(0.0, abs=1e-12)
    assert atr.value == pytest.approx(0.0, abs=1e-12)


def test_ewma_volatility_hand_calculated() -> None:
    lam = 0.94
    ewma = EWMAVolatility(lam=lam)
    assert ewma.value is None
    assert ewma.variance is None
    assert ewma.initialized is False

    closes = [100.0, 101.0, 100.5, 102.0]
    assert ewma.update(closes[0]) is None
    assert ewma.initialized is False

    r1 = math.log(closes[1] / closes[0])
    var1 = r1 * r1
    assert ewma.update(closes[1]) == pytest.approx(math.sqrt(var1), abs=1e-12)
    assert ewma.variance == pytest.approx(var1, abs=1e-12)
    assert ewma.initialized is True

    r2 = math.log(closes[2] / closes[1])
    var2 = lam * var1 + (1.0 - lam) * r2 * r2
    assert ewma.update(closes[2]) == pytest.approx(math.sqrt(var2), abs=1e-12)
    assert ewma.variance == pytest.approx(var2, abs=1e-12)

    r3 = math.log(closes[3] / closes[2])
    var3 = lam * var2 + (1.0 - lam) * r3 * r3
    assert ewma.update(closes[3]) == pytest.approx(math.sqrt(var3), abs=1e-12)
    assert ewma.value == pytest.approx(math.sqrt(var3), abs=1e-12)
    assert 0.0 < ewma.value < 0.1


def test_ewma_volatility_default_lambda_reasonable() -> None:
    ewma = EWMAVolatility()
    for i in range(1, 51):
        sigma = ewma.update(100.0 + (i % 2))
    assert sigma is not None
    assert 0.0 < sigma < 0.05
    assert ewma.initialized is True


def test_vol_percentile_small_window() -> None:
    vp = VolPercentile(window=4)
    assert vp.value is None
    assert vp.initialized is False

    assert vp.update(10.0) is None
    assert vp.initialized is False

    # [10, 20], 2 <= 20 -> 2 / 2
    assert vp.update(20.0) == pytest.approx(1.0)
    assert vp.initialized is True
    assert vp.value == pytest.approx(1.0)

    # [10, 20, 30], 3 <= 30 -> 3 / 3
    assert vp.update(30.0) == pytest.approx(1.0)

    # [10, 20, 30, 15], 2 <= 15 -> 2 / 4
    assert vp.update(15.0) == pytest.approx(0.5)

    # window full: [20, 30, 15, 25], 3 <= 25 -> 3 / 4
    assert vp.update(25.0) == pytest.approx(0.75)
    assert vp.value == pytest.approx(0.75)

    # [30, 15, 25, 5], 1 <= 5 -> 1 / 4
    assert vp.update(5.0) == pytest.approx(0.25)
    assert vp.value == pytest.approx(0.25)


def test_vol_percentile_ties_count_as_less_or_equal() -> None:
    vp = VolPercentile(window=3)
    assert vp.update(5.0) is None
    assert vp.update(5.0) == pytest.approx(1.0)
    assert vp.update(5.0) == pytest.approx(1.0)


def test_ema_hand_calculated() -> None:
    ema = EMA(period=3)  # alpha = 2 / 4 = 0.5
    assert ema.value is None
    assert ema.initialized is False

    assert ema.update(10.0) == pytest.approx(10.0)
    assert ema.initialized is False

    # 0.5 * 20 + 0.5 * 10
    assert ema.update(20.0) == pytest.approx(15.0)
    assert ema.initialized is False

    # 0.5 * 30 + 0.5 * 15
    assert ema.update(30.0) == pytest.approx(22.5)
    assert ema.initialized is True
    assert ema.value == pytest.approx(22.5)

    # 0.5 * 40 + 0.5 * 22.5
    assert ema.update(40.0) == pytest.approx(31.25)
    assert ema.value == pytest.approx(31.25)


def test_adx_sustained_uptrend() -> None:
    adx = ADX(period=14)
    assert adx.value is None
    assert adx.plus_di is None
    assert adx.minus_di is None
    assert adx.initialized is False

    results: list[float | None] = []
    for i in range(40):
        price = 100.0 + i
        results.append(adx.update(price, price, price))
        if i == 25:
            assert adx.initialized is False
            assert adx.value is None
        if i == 26:
            assert adx.initialized is True

    # Seed sums complete at bar 14; 14 DX values complete at bar 27 = 2*14 - 1
    assert results[12] is None
    assert results[25] is None
    assert results[26] is not None

    assert adx.plus_di is not None and adx.minus_di is not None
    assert adx.plus_di > adx.minus_di
    assert adx.plus_di == pytest.approx(100.0, abs=1e-9)
    assert adx.minus_di == pytest.approx(0.0, abs=1e-9)
    assert adx.value is not None
    assert adx.value > 20.0
    assert adx.value == pytest.approx(results[-1], abs=1e-12)


def test_adx_constant_price_is_zero() -> None:
    adx = ADX(period=14)
    result = None
    for _ in range(40):
        result = adx.update(100.0, 100.0, 100.0)

    assert adx.initialized is True
    assert result == pytest.approx(0.0, abs=1e-12)
    assert adx.value == pytest.approx(0.0, abs=1e-12)
    assert adx.plus_di == pytest.approx(0.0, abs=1e-12)
    assert adx.minus_di == pytest.approx(0.0, abs=1e-12)


def test_adx_stays_bounded_on_mixed_series() -> None:
    adx = ADX(period=5)
    price = 100.0
    for i in range(80):
        price += 1.0 if i % 3 != 0 else -1.5
        high = price + 0.5
        low = price - 0.5
        value = adx.update(high, low, price)
        if value is not None:
            assert 0.0 <= value <= 100.0


def test_all_indicators_repeated_update_no_error() -> None:
    atr = ATR(period=3)
    ewma = EWMAVolatility()
    vp = VolPercentile(window=5)
    ema = EMA(period=5)
    adx = ADX(period=5)

    for i in range(100):
        high = 100.0 + (i % 7)
        low = high - 2.0
        close = high - 1.0
        atr.update(high, low, close)
        ewma.update(close)
        vp.update(0.5)
        ema.update(close)
        adx.update(high, low, close)

        for indicator in (atr, ewma, vp, ema, adx):
            value = indicator.value
            if value is not None:
                assert math.isfinite(value)
