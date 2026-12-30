"""Independent Risk Engine (doc section 9, 10)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal

from apg.core.config import GridConfig, InstrumentConfig, RiskConfig
from apg.core.types import RiskState, to_decimal


@dataclass(slots=True)
class AccountState:
    equity: Decimal
    available_margin: Decimal
    position_qty: Decimal
    avg_entry_price: Decimal
    mark_price: Decimal
    liquidation_price: Decimal | None = None
    open_buy_qty: Decimal = Decimal("0")
    open_buy_notional: Decimal = Decimal("0")
    initial_equity: Decimal = Decimal("0")
    # Account-wide collateral net of maintenance on other positions.
    cross_collateral: Decimal | None = None


@dataclass(slots=True)
class RiskInputs:
    account: AccountState
    close_price: Decimal
    grid_bottom: Decimal
    daily_atr: Decimal
    vol_percentile: float | None = None
    regime: object | None = None  # Regime
    reconcile_ok: bool = True
    data_ok: bool = True
    profit_below_floor: bool = False
    atr_ratio: float | None = None


@dataclass(slots=True)
class RiskEvaluation:
    state: RiskState
    reasons: list[str] = field(default_factory=list)
    inventory_utilization: float = 0.0
    q_grid_max: Decimal = Decimal("0")
    margin_ratio: float = 0.0
    liq_distance_atr: float | None = None
    full_fill_liq_price: Decimal | None = None
    full_fill_liq_ok: bool = True
    buy_factor: float = 1.0


def isolated_long_liquidation_price(
    entry_price: Decimal, leverage: int, mmr: Decimal
) -> Decimal:
    """P_liq ≈ P_entry * (1 - 1/L + MMR)."""
    return entry_price * (Decimal("1") - Decimal("1") / Decimal(leverage) + mmr)


def cross_long_liquidation_price(
    qty: Decimal, cost: Decimal, collateral: Decimal, mmr: Decimal
) -> Decimal | None:
    """Estimate the long liquidation boundary with other instrument marks held flat."""
    if qty <= 0:
        return None
    return max(Decimal("0"), (cost - collateral) / (qty * (1 - mmr)))


class RiskEngine:
    def __init__(
        self,
        risk_config: RiskConfig,
        grid_config: GridConfig,
        instrument: InstrumentConfig,
    ) -> None:
        self.risk = risk_config
        self.grid = grid_config
        self.instrument = instrument
        self.last: RiskEvaluation | None = None
        self.last_inputs: RiskInputs | None = None
        self._w_grid_max_f: float | None = None
        self._w_grid_max_d: Decimal = Decimal("0")
        self._liq_buf_f: float | None = None
        self._liq_buf_d: Decimal = Decimal("0")

    def preflight(self, qty: Decimal, notional: Decimal) -> list[str]:
        """Evaluate the incremental batch without changing the current risk state."""
        inputs = self.last_inputs
        if inputs is None:
            return ["missing_account"]
        acc = inputs.account
        projected = replace(
            acc,
            available_margin=acc.available_margin - notional / Decimal(self.instrument.leverage),
            open_buy_qty=acc.open_buy_qty + qty,
            open_buy_notional=acc.open_buy_notional + notional,
        )
        ev = self._evaluate(replace(inputs, account=projected))
        reasons = ev.reasons.copy() if ev.state in (RiskState.HIGH_RISK, RiskState.EMERGENCY) else []
        if projected.available_margin < 0:
            reasons.append("insufficient_margin")
        if acc.position_qty * acc.mark_price + projected.open_buy_notional > acc.equity * self._w_grid_max_d:
            reasons.append("grid_budget")
        return reasons

    def evaluate(self, inputs: RiskInputs) -> RiskEvaluation:
        self.last_inputs = inputs
        self.last = self._evaluate(inputs)
        return self.last

    def _evaluate(self, inputs: RiskInputs) -> RiskEvaluation:
        acc = inputs.account
        equity = acc.equity
        mark = acc.mark_price
        leverage = self.instrument.leverage
        mmr = self.instrument.maintenance_margin_rate

        wgm = self.grid.w_grid_max
        if wgm != self._w_grid_max_f:
            self._w_grid_max_f = wgm
            self._w_grid_max_d = to_decimal(wgm)
        q_grid_max = (
            equity * self._w_grid_max_d / mark if mark > 0 and equity > 0 else Decimal("0")
        )
        utilization = float(acc.position_qty / q_grid_max) if q_grid_max > 0 else 0.0
        margin_ratio = float(acc.available_margin / equity) if equity > 0 else 0.0

        liq_distance_atr: float | None = None
        if acc.liquidation_price is not None and inputs.daily_atr > 0:
            liq_distance_atr = float((mark - acc.liquidation_price) / inputs.daily_atr)

        total_qty = acc.position_qty + acc.open_buy_qty
        full_fill_liq: Decimal | None = None
        full_fill_ok = True
        if total_qty > 0:
            avg_full = (
                acc.position_qty * acc.avg_entry_price + acc.open_buy_notional
            ) / total_qty
            if self.instrument.margin_mode == "cross":
                collateral = acc.cross_collateral
                if collateral is None:
                    collateral = equity - acc.position_qty * (mark - acc.avg_entry_price)
                full_fill_liq = cross_long_liquidation_price(total_qty, avg_full * total_qty, collateral, mmr)
                assert full_fill_liq is not None
            else:
                full_fill_liq = isolated_long_liquidation_price(avg_full, leverage, mmr)
            lb = self.risk.full_fill_liq_buffer_atr
            if lb != self._liq_buf_f:
                self._liq_buf_f = lb
                self._liq_buf_d = to_decimal(lb)
            full_fill_ok = full_fill_liq < (
                inputs.grid_bottom - inputs.daily_atr * self._liq_buf_d
            )

        vol_pct = inputs.vol_percentile
        regime_val = getattr(inputs.regime, "value", inputs.regime)

        emergency: list[str] = []
        high_risk: list[str] = []
        warning: list[str] = []

        if liq_distance_atr is not None and liq_distance_atr <= self.risk.liq_distance_emergency_atr:
            emergency.append("liq_distance")
        if equity <= 0:
            high_risk.append("nonpositive_equity")
        if not inputs.data_ok:
            high_risk.append("data_unavailable")
        if not inputs.reconcile_ok:
            high_risk.append("reconcile_mismatch")
        if utilization >= self.risk.high_risk_inventory_utilization:
            high_risk.append("inventory_full")
        if inputs.grid_bottom > 0 and inputs.close_price < inputs.grid_bottom:
            high_risk.append("below_grid_bottom")
        extreme_vol_hit = (vol_pct is not None and vol_pct >= self.risk.high_risk_vol_percentile) or regime_val == "EXTREME_VOL"
        if extreme_vol_hit and self.risk.extreme_vol_min_atr_ratio > 0 and inputs.atr_ratio is not None:
            extreme_vol_hit = inputs.atr_ratio >= self.risk.extreme_vol_min_atr_ratio
        if extreme_vol_hit:
            high_risk.append("extreme_vol")
        if margin_ratio < self.risk.min_available_margin_ratio:
            high_risk.append("low_margin")
        if not full_fill_ok:
            high_risk.append("full_fill_liq_assertion")
        if (
            self.risk.max_drawdown_pct is not None
            and acc.initial_equity > 0
            and equity > 0
            and float((acc.initial_equity - equity) / acc.initial_equity) > self.risk.max_drawdown_pct
        ):
            high_risk.append("max_drawdown")

        if utilization >= self.risk.warning_inventory_utilization:
            warning.append("inventory_warning")
        if (vol_pct is not None and vol_pct >= self.risk.warning_vol_percentile) or regime_val == "HIGH_VOL":
            warning.append("high_vol")
        if margin_ratio < self.risk.warning_available_margin_ratio:
            warning.append("margin_warning")
        if inputs.profit_below_floor:
            warning.append("profit_below_floor")

        if emergency:
            state = RiskState.EMERGENCY
            reasons = emergency + high_risk + warning
        elif high_risk:
            state = RiskState.HIGH_RISK
            reasons = high_risk + warning
        elif warning:
            state = RiskState.WARNING
            reasons = warning
        else:
            state = RiskState.NORMAL
            reasons = []

        if state is RiskState.NORMAL:
            buy_factor = 1.0
        elif state is RiskState.WARNING:
            buy_factor = self.risk.warning_buy_factor
        else:
            buy_factor = 0.0

        evaluation = RiskEvaluation(
            state=state,
            reasons=reasons,
            inventory_utilization=utilization,
            q_grid_max=q_grid_max,
            margin_ratio=margin_ratio,
            liq_distance_atr=liq_distance_atr,
            full_fill_liq_price=full_fill_liq,
            full_fill_liq_ok=full_fill_ok,
            buy_factor=buy_factor,
        )
        return evaluation
