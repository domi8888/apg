from datetime import datetime, timedelta, timezone

from apg.core.config import FillRateConfig
from apg.core.fill_rate import FillRateController

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _profit(spacing: float) -> float:
    # spacing 80 -> 0.0075; spacing 50 -> 0.0046875
    return 0.6 * spacing / (0.8 * 50000.0)


def _update(ctrl, now, fills, delta_base=80.0, regime=1.0, inv=0.0, floor=0.001):
    return ctrl.update(
        now=now,
        fill_timestamps=fills,
        delta_base=delta_base,
        regime_factor=regime,
        delta_min=3.0,
        delta_max=1500.0,
        profit_at_spacing=_profit,
        min_profit_floor_rate=floor,
        inventory_utilization=inv,
    )


def test_disabled_returns_one():
    ctrl = FillRateController(FillRateConfig(enabled=False))
    fills = [T0 - timedelta(minutes=i) for i in range(20)]
    assert _update(ctrl, T0, fills) == 1.0
    assert ctrl.history == []


def test_min_sample_and_cooldown():
    ctrl = FillRateController(FillRateConfig())
    assert _update(ctrl, T0, [T0 - timedelta(minutes=1)]) == 1.0
    assert ctrl.history == []

    # actual freq = 10 fills/2h = 5/h > target 4 -> ratio 1.25 -> raw 1.118 (within expand step 20%)
    fills = [T0 - timedelta(minutes=i) for i in range(10)]
    f = _update(ctrl, T0, fills)
    assert abs(f - 1.25**0.5) < 1e-9
    assert ctrl.history[-1].reason == "expand"

    # within cooldown -> unchanged
    later = T0 + timedelta(minutes=10)
    fills2 = [later - timedelta(minutes=i) for i in range(30)]
    assert _update(ctrl, later, fills2) == f


def test_tighten_step_ten_percent():
    ctrl = FillRateController(FillRateConfig())
    # 1 fill in 2h window (need min_sample 3) -> use 3 fills -> 1.5/h < 4 -> ratio .375 -> raw .612
    fills = [T0 - timedelta(minutes=i) for i in range(3)]
    f = _update(ctrl, T0, fills)
    # tighten step 10% -> 0.9 (raw 0.612 lower, step limits to 10%)
    assert abs(f - 0.9) < 1e-9
    assert ctrl.history[-1].reason == "tighten"
    # cooldown respected
    assert _update(ctrl, T0 + timedelta(minutes=5), fills) == 0.9
    # after cooldown keeps tightening
    later = T0 + timedelta(minutes=31)
    fills2 = [later - timedelta(minutes=i) for i in range(3)]
    f2 = _update(ctrl, later, fills2, floor=0.0005)
    assert abs(f2 - 0.81) < 1e-9
    # with default floor 0.001 the next tighten is blocked (profit at 64.8 spacing = 0.000972)
    f3 = _update(ctrl, later + timedelta(minutes=31), fills2, floor=0.001)
    assert abs(f3 - 0.81) < 1e-9


def test_hot_inventory_expands_faster():
    ctrl = FillRateController(FillRateConfig())
    # 30 fills/2h = 15/h, ratio 3.75, raw 1.936 > 1+0.2*1.5
    fills = [T0 - timedelta(minutes=i * 4) for i in range(30)]
    f = _update(ctrl, T0, fills, inv=0.6)
    # expand step 20% * 1.5 = 30% -> capped at 1.3
    assert abs(f - 1.3) < 1e-9
    assert ctrl.history[-1].reason == "expand_hot_inventory"


def test_profit_floor_blocks_tighten():
    ctrl = FillRateController(FillRateConfig())
    fills = [T0 - timedelta(minutes=i) for i in range(3)]
    # floor above profit at 72 (0.9*80) -> 0.00675; require 0.01
    f = _update(ctrl, T0, fills, floor=0.01)
    assert f == 1.0
    assert ctrl.history == []
    # floor below -> tighten allowed
    f2 = _update(ctrl, T0, fills, floor=0.001)
    assert abs(f2 - 0.9) < 1e-9


def test_factor_bounds():
    ctrl = FillRateController(FillRateConfig())
    fills = [T0 - timedelta(minutes=i) for i in range(100)]
    for i in range(20):
        now = T0 + timedelta(minutes=31 * i)
        fs = [now - timedelta(minutes=j) for j in range(100)]
        _update(ctrl, now, fs)
    assert ctrl.factor <= 2.0

    ctrl2 = FillRateController(FillRateConfig())
    for i in range(40):
        now = T0 + timedelta(minutes=31 * i)
        fs = [now - timedelta(minutes=j) for j in range(3)]
        _update(ctrl2, now, fs)
    assert ctrl2.factor >= 0.5


def test_count_fills_window():
    ctrl = FillRateController(FillRateConfig(window_minutes=120))
    ts = [T0 - timedelta(minutes=10), T0 - timedelta(minutes=130), T0 - timedelta(minutes=121)]
    assert ctrl.count_fills(T0, ts) == 1
