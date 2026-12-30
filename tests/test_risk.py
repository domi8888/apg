from decimal import Decimal

from apg.core.config import GridConfig, InstrumentConfig, RiskConfig
from apg.core.regime import Regime
from apg.core.risk import AccountState, RiskEngine, RiskInputs, isolated_long_liquidation_price
from apg.core.types import RiskState


def _engine():
    return RiskEngine(RiskConfig(), GridConfig(), InstrumentConfig())


def _account(**kw):
    defaults = dict(
        equity=Decimal("10000"),
        available_margin=Decimal("8000"),
        position_qty=Decimal("0"),
        avg_entry_price=Decimal("0"),
        mark_price=Decimal("50000"),
        liquidation_price=None,
        open_buy_qty=Decimal("0"),
        open_buy_notional=Decimal("0"),
        initial_equity=Decimal("10000"),
    )
    defaults.update(kw)
    return AccountState(**defaults)


def _inputs(account, **kw):
    defaults = dict(
        account=account,
        close_price=Decimal("50000"),
        grid_bottom=Decimal("45000"),
        daily_atr=Decimal("1000"),
        vol_percentile=0.5,
        regime=Regime.RANGE,
        reconcile_ok=True,
        data_ok=True,
        profit_below_floor=False,
    )
    defaults.update(kw)
    return RiskInputs(**defaults)


def test_liquidation_formula():
    p = isolated_long_liquidation_price(Decimal("50000"), 3, Decimal("0.005"))
    # 50000 * (1 - 1/3 + 0.005) = 50000 * 0.671666...
    assert abs(float(p) - 33583.3333) < 0.01


def test_normal_state():
    ev = _engine().evaluate(_inputs(_account()))
    assert ev.state is RiskState.NORMAL
    assert ev.buy_factor == 1.0
    assert ev.reasons == []


def test_warning_inventory_and_high_vol():
    ev = _engine().evaluate(_inputs(_account(position_qty=Decimal("0.32")), vol_percentile=0.85))
    # q_grid_max = 10000*2/50000 = 0.4 -> util 0.8 >= 0.75 warning
    assert ev.state is RiskState.WARNING
    assert "inventory_warning" in ev.reasons
    assert "high_vol" in ev.reasons
    assert ev.buy_factor == 0.5


def test_high_risk_inventory_full_pauses_buys():
    ev = _engine().evaluate(_inputs(_account(position_qty=Decimal("0.4"))))
    assert ev.state is RiskState.HIGH_RISK
    assert "inventory_full" in ev.reasons
    assert ev.buy_factor == 0.0


def test_high_risk_below_grid_bottom_and_extreme_vol():
    ev = _engine().evaluate(_inputs(_account(), close_price=Decimal("44000"), vol_percentile=0.96))
    assert ev.state is RiskState.HIGH_RISK
    assert "below_grid_bottom" in ev.reasons
    assert "extreme_vol" in ev.reasons
    assert ev.buy_factor == 0.0


def test_high_risk_data_and_reconcile():
    assert _engine().evaluate(_inputs(_account(), data_ok=False)).state is RiskState.HIGH_RISK
    assert _engine().evaluate(_inputs(_account(), reconcile_ok=False)).state is RiskState.HIGH_RISK


def test_low_margin_high_risk():
    ev = _engine().evaluate(_inputs(_account(available_margin=Decimal("1000"))))
    # margin_ratio = 0.1 < 0.2
    assert ev.state is RiskState.HIGH_RISK
    assert "low_margin" in ev.reasons


def test_emergency_liq_distance():
    acc = _account(
        position_qty=Decimal("0.3"),
        avg_entry_price=Decimal("49000"),
        liquidation_price=Decimal("49950"),
    )
    ev = _engine().evaluate(_inputs(acc))
    assert ev.state is RiskState.EMERGENCY
    assert "liq_distance" in ev.reasons
    assert ev.buy_factor == 0.0


def test_full_fill_liq_assertion():
    # heavy open buys push full-fill avg entry (80000) and liq (53733) above grid_bottom - 1 ATR (44000)
    acc = _account(
        open_buy_qty=Decimal("0.5"),
        open_buy_notional=Decimal("40000"),
    )
    ev = _engine().evaluate(_inputs(acc))
    assert ev.full_fill_liq_ok is False
    assert "full_fill_liq_assertion" in ev.reasons
    assert ev.state is RiskState.HIGH_RISK


def test_profit_below_floor_warning():
    ev = _engine().evaluate(_inputs(_account(), profit_below_floor=True))
    assert ev.state is RiskState.WARNING
    assert ev.buy_factor == 0.5


def test_max_drawdown_optional():
    eng = RiskEngine(RiskConfig(max_drawdown_pct=0.05), GridConfig(), InstrumentConfig())
    ev = eng.evaluate(_inputs(_account(equity=Decimal("9000"))))
    assert "max_drawdown" in ev.reasons
    assert ev.state is RiskState.HIGH_RISK


def test_preflight_includes_working_buys_and_reserves_margin_without_mutating_risk():
    engine = _engine()
    acc = _account(available_margin=Decimal("2500"), open_buy_notional=Decimal("1000"),
                   open_buy_qty=Decimal("0.02"))
    original = engine.evaluate(_inputs(acc))
    assert not engine.preflight(Decimal("0.01"), Decimal("500"))
    assert "low_margin" in engine.preflight(Decimal("0.04"), Decimal("2000"))
    assert "grid_budget" in engine.preflight(Decimal("0.4"), Decimal("20000"))
    assert engine.last is original
    assert acc.open_buy_notional == Decimal("1000")


def test_cross_full_fill_uses_collateral_instead_of_configured_leverage():
    engine = RiskEngine(RiskConfig(), GridConfig(), InstrumentConfig(margin_mode="cross"))
    acc = _account(cross_collateral=Decimal("500"))
    engine.evaluate(_inputs(acc))
    assert "full_fill_liq_assertion" in engine.preflight(Decimal("0.1"), Decimal("5000"))
    acc.cross_collateral = Decimal("10000")
    assert engine.preflight(Decimal("0.1"), Decimal("5000")) == []
