from decimal import Decimal

from apg.core.config import ProfitConfig
from apg.core.profit import (
    apply_spacing_coupling,
    compute_target_rate,
    profit_rate_for_spacing,
    target_sell_price,
)


def test_compute_target_rate_clamped():
    cfg = ProfitConfig()
    # raw = 0.6 * 0.01 = 0.006 within [0.001, 0.015]
    assert compute_target_rate(0.01, 0.0, cfg) == Decimal("0.006")
    assert compute_target_rate(0.0, 0.0, cfg) == Decimal("0.001")
    assert compute_target_rate(0.10, 0.0, cfg) == Decimal("0.015")


def test_compute_target_rate_sigma_term():
    cfg = ProfitConfig(k_sigma=0.5, holding_horizon_bars=4)
    # sigma_H = 0.01 * sqrt(4) = 0.02, raw = 0.6*0.002 + 0.5*0.02 = 0.0112
    g = compute_target_rate(0.002, 0.01, cfg)
    assert abs(float(g) - 0.0112) < 1e-9


def test_spacing_coupling_caps_target_rate():
    cfg = ProfitConfig(cost_buffer=0.0005)
    # cap = 1/100 - 0.0005 = 0.0095
    g = apply_spacing_coupling(Decimal("0.012"), Decimal("1"), Decimal("100"), cfg)
    assert g == Decimal("0.0095")
    g2 = apply_spacing_coupling(Decimal("0.005"), Decimal("1"), Decimal("100"), cfg)
    assert g2 == Decimal("0.005")
    assert apply_spacing_coupling(Decimal("0.005"), Decimal("0.01"), Decimal("100"), cfg) == Decimal("0")


def test_target_sell_price_rounds_up():
    p = target_sell_price(Decimal("100"), Decimal("0.5"), Decimal("0"), Decimal("0.006"), Decimal("0.1"))
    # 100.6 exactly
    assert p == Decimal("100.6")
    p2 = target_sell_price(Decimal("100"), Decimal("1"), Decimal("0.1"), Decimal("0.01"), Decimal("0.1"))
    # 100 + 1.1 = 101.1
    assert p2 == Decimal("101.1")
    p3 = target_sell_price(Decimal("100.03"), Decimal("1"), Decimal("0"), Decimal("0.001"), Decimal("0.1"))
    # 100.13003 -> 100.2
    assert p3 == Decimal("100.2")


def test_profit_rate_for_spacing_matches_coupling():
    cfg = ProfitConfig()
    # spacing 1 on price 100 -> atr_ratio = 1/(0.8*100)=0.0125, g=0.6*0.0125=0.0075, cap=0.0095
    r = profit_rate_for_spacing(1.0, 100.0, 0.8, cfg)
    assert abs(r - 0.0075) < 1e-9
    # tight spacing hits coupling cap: 0.1/100 - 0.0005 = 0.0005
    r2 = profit_rate_for_spacing(0.1, 100.0, 0.8, cfg)
    assert abs(r2 - 0.0005) < 1e-9
