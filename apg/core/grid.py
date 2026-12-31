"""Dynamic buy grid calculation (doc section 6)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal

from apg.core.config import GridConfig, InstrumentConfig
from apg.core.types import quantize_down, quantize_up, to_decimal


def _clamp(value: Decimal, lo: Decimal, hi: Decimal) -> Decimal:
    return max(lo, min(hi, value))


@dataclass(frozen=True, slots=True)
class GridLevel:
    level: int
    price: Decimal
    qty: Decimal
    spacing: Decimal


@dataclass
class GridResult:
    delta: Decimal
    delta_base: Decimal
    delta_min: Decimal
    delta_max: Decimal
    levels: list[GridLevel] = field(default_factory=list)
    q_notional: Decimal = Decimal("0")
    inventory_factor: Decimal = Decimal("0")
    inventory_utilization: float = 0.0
    budget: Decimal = Decimal("0")
    remaining_budget: Decimal = Decimal("0")


def compute_delta(
    atr: float,
    price: float,
    fill_factor: float,
    regime_factor: float,
    avg_spread: float,
    sigma_long: float,
    config: GridConfig,
    instrument: InstrumentConfig,
    inv_factor: float = 1.0,
    weekend_factor: float = 1.0,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Return (delta, delta_base, delta_min, delta_max).

    delta = clamp(delta_min, delta_max, k_ATR * ATR * fill_factor * regime_factor * inv_factor * weekend_factor)
    delta_min = max(spread_mult * avg_spread, min_ticks * tick, c_long * sigma_long * price, delta_min_pct * price)
    """
    if price <= 0:
        raise ValueError("price must be positive")
    tick = float(instrument.tick_size)
    base = config.k_atr * atr
    spread_floor = config.delta_min_spread_mult * avg_spread
    tick_floor = config.delta_min_ticks * tick
    long_floor = config.c_long * sigma_long * price
    pct_floor = config.delta_min_pct * price
    delta_min = max(spread_floor, tick_floor, long_floor, pct_floor)
    delta_max = config.delta_max_pct * price
    if delta_min > delta_max:
        delta_min = delta_max
    raw = base * fill_factor * regime_factor * inv_factor * weekend_factor
    delta = _clamp(to_decimal(raw), to_decimal(delta_min), to_decimal(delta_max))
    return (
        delta.quantize(Decimal("0.000001")),
        to_decimal(base),
        to_decimal(delta_min),
        to_decimal(delta_max),
    )


def _cached_dec(cache: dict | None, val: float) -> Decimal:
    if cache is None:
        return to_decimal(val)
    dmap = cache.get("_dec")
    if dmap is None:
        dmap = {}
        cache["_dec"] = dmap
    res = dmap.get(val)
    if res is None:
        if len(dmap) > 1024:
            dmap.clear()
        res = to_decimal(val)
        dmap[val] = res
    return res


def calculate_grid(
    anchor: Decimal,
    price: Decimal,
    delta: Decimal,
    equity: Decimal,
    position_qty: Decimal,
    open_buy_qty: Decimal,
    open_buy_notional: Decimal,
    inventory_utilization: float,
    regime_buy_factor: float,
    risk_buy_factor: float,
    config: GridConfig,
    instrument: InstrumentConfig,
    occupied_levels: set[int] | None = None,
    open_lot_prices: list[Decimal] | None = None,
    sizing_delta: Decimal | None = None,
    market_price: Decimal | None = None,
    stress_drawdown_override: float | None = None,
    position_cost: Decimal | None = None,
    _cache: dict | None = None,
    _out_bounds: list[Decimal | None] | None = None,
    _out_s_guard: dict | None = None,
) -> GridResult:
    """Build buy ladder Bid_i = anchor - i*delta with risk-budget sizing.

    ``occupied_levels`` are grid levels whose slot is currently held by an open lot;
    they are skipped so a level is re-armed only after its lot is sold.
    """
    tick = instrument.tick_size
    step = instrument.step_size
    if price <= 0 or equity <= 0 or delta <= 0:
        if _out_bounds is not None:
            _out_bounds[:] = [None, None]
        return GridResult(
            delta=delta,
            delta_base=Decimal("0"),
            delta_min=Decimal("0"),
            delta_max=Decimal("0"),
            inventory_utilization=inventory_utilization,
        )

    budget = equity * _cached_dec(_cache, config.w_grid_max)
    eff_d = stress_drawdown_override if (stress_drawdown_override is not None and stress_drawdown_override > 0) else config.stress_drawdown
    stress_drawdown = _cached_dec(_cache, eff_d)
    eff_sizing_delta = sizing_delta if (sizing_delta is not None and sizing_delta > 0) else delta
    growth = config.level_spacing_growth
    if growth > 0.0:
        r = float(eff_sizing_delta / price)
        d_f = float(eff_d)
        if r > 0.0 and d_f > 0.0:
            n_eff = math.log1p(d_f * growth / r) / math.log1p(growth)
            q_notional = budget / to_decimal(max(1.0, n_eff))
        else:
            q_notional = Decimal("0")
    else:
        q_notional = budget * eff_sizing_delta / (stress_drawdown * price)

    inv = max(0.0, min(1.0, inventory_utilization))
    if not config.inventory_decay or inv <= 0.0:
        inv_factor_f = 1.0
    else:
        inv_factor_f = max(0.0, 1.0 - inv ** config.beta)
    inv_factor = _cached_dec(_cache, inv_factor_f) if (inv_factor_f == 1.0 or inv_factor_f == 0.0) else to_decimal(inv_factor_f)

    low_inv_boost_f = 1.0
    if (
        config.low_inv_boost_max_util > 0.0
        and config.low_inv_boost_mult > 1.0
        and inv < config.low_inv_boost_max_util
    ):
        if config.low_inv_boost_taper:
            low_inv_boost_f = 1.0 + (config.low_inv_boost_mult - 1.0) * (
                1.0 - inv / config.low_inv_boost_max_util
            )
        else:
            low_inv_boost_f = config.low_inv_boost_mult

    position_notional = position_cost if (position_cost is not None and config.budget_uses_realized_equity) else (position_qty * price)
    remaining_budget = max(Decimal("0"), budget - position_notional - open_buy_notional)

    use_weighted = (
        config.fixed_qty is None
        and (
            config.cumulative_quantization
            or config.level_weight_factor != 1.0
            or (config.near_field_levels > 0 and config.near_field_weight_mult != 1.0)
        )
    )

    max_single_notional_dec = _cached_dec(_cache, config.max_single_order_notional_frac)
    max_single_notional = budget * max_single_notional_dec
    qty = Decimal("0")
    if not use_weighted:
        qty_base = q_notional / price
        qty_raw = (
            qty_base
            * inv_factor
            * _cached_dec(_cache, low_inv_boost_f)
            * _cached_dec(_cache, max(0.0, regime_buy_factor))
            * _cached_dec(_cache, max(0.0, risk_buy_factor))
        )
        max_single_qty = max_single_notional / price
        qty_raw = min(qty_raw, max_single_qty)
        qty = quantize_down(qty_raw, step)
        if config.fixed_qty is not None:
            # 固定数量模式：小单无法再按库存因子细分（0.002 会被取整成 0.001），
            # 库存控制交给风险预算上限；只按状态机/风控买入因子及低库存加速倍数缩放
            factor = (
                _cached_dec(_cache, max(0.0, regime_buy_factor))
                * _cached_dec(_cache, max(0.0, risk_buy_factor))
                * _cached_dec(_cache, low_inv_boost_f)
            )
            qty = quantize_down(_cached_dec(_cache, config.fixed_qty) * factor, step)
        if (
            config.min_order_notional_floor
            and config.fixed_qty is None
            and qty_raw > 0
            and remaining_budget >= instrument.min_notional
            and (qty < instrument.min_qty or qty * price < instrument.min_notional)
        ):
            min_for_notional = quantize_up(instrument.min_notional / price, step)
            floor_qty = max(instrument.min_qty, min_for_notional)
            if floor_qty <= max_single_qty and floor_qty * price <= remaining_budget:
                qty = floor_qty

    result = GridResult(
        delta=delta,
        delta_base=Decimal("0"),
        delta_min=Decimal("0"),
        delta_max=Decimal("0"),
        q_notional=q_notional,
        inventory_factor=inv_factor,
        inventory_utilization=inv,
        budget=budget,
        remaining_budget=remaining_budget,
    )

    if remaining_budget <= 0:
        if _out_bounds is not None:
            _out_bounds[:] = [None, None]
        if _out_s_guard is not None:
            _out_s_guard["valid"] = False
        return result
    if not use_weighted and (qty < instrument.min_qty or qty * price < instrument.min_notional):
        if _out_bounds is not None:
            _out_bounds[:] = [None, None]
        if _out_s_guard is not None:
            _out_s_guard["valid"] = False
        return result

    eff_ceiling = price
    if config.post_only_use_market_price and market_price is not None and market_price > 0:
        eff_ceiling = min(price, market_price)

    buy_scale_f = (
        inv_factor_f
        * low_inv_boost_f
        * max(0.0, regime_buy_factor)
        * max(0.0, risk_buy_factor)
    )
    budget_f = float(budget)
    max_single_notional_f = budget_f * float(config.max_single_order_notional_frac)
    step_f = float(step)
    min_qty = instrument.min_qty
    min_notional = instrument.min_notional
    cum_quant = config.cumulative_quantization
    min_not_floor = config.min_order_notional_floor

    level_notionals_f: list[float] = []
    track_guard = _out_s_guard is not None and use_weighted
    any_capped = False
    any_floored = False
    s_guard_ok = track_guard
    s_lo = 0.0
    s_hi = float("inf")
    s_eps = 1e-7
    cum_c = 0.0
    w_norm = 1.0
    w_max = 0.0
    raw_weights: list[float] | None = None
    if use_weighted:
        r_f = float(eff_sizing_delta / price)
        d_f = float(eff_d)
        if r_f > 0.0 and d_f > 0.0:
            if growth > 0.0:
                n_eff_w = max(1.0, math.log1p(d_f * growth / r_f) / math.log1p(growth))
            else:
                n_eff_w = max(1.0, d_f / r_f)
        else:
            n_eff_w = 1.0
        m_cov = max(1, min(config.max_levels, int(math.ceil(n_eff_w))))
        frac_last = max(0.0, min(1.0, n_eff_w - (m_cov - 1)))
        if frac_last <= 0.0:
            frac_last = 1.0
        w_key = (config.max_levels, config.level_weight_factor, config.near_field_levels, config.near_field_weight_mult)
        if _cache is not None:
            raw_weights = _cache.get("_raw_weights") if _cache.get("_raw_weights_key") == w_key else None
        if raw_weights is None:
            wf = max(0.05, float(config.level_weight_factor))
            nf_lvls = max(0, int(config.near_field_levels))
            nf_mult = max(0.05, float(config.near_field_weight_mult))
            raw_weights = []
            w_cur = 1.0
            for lv in range(1, config.max_levels + 1):
                w = w_cur * nf_mult if lv <= nf_lvls else w_cur
                raw_weights.append(w)
                w_cur *= wf
            if _cache is not None:
                _cache["_raw_weights_key"] = w_key
                _cache["_raw_weights"] = raw_weights
        w_norm = sum(raw_weights[: m_cov - 1]) + frac_last * raw_weights[m_cov - 1]
        if w_norm <= 0.0:
            w_norm = 1.0
        scale_over_norm = budget_f * buy_scale_f / w_norm
        for w in raw_weights:
            b_lv = w * scale_over_norm
            level_notionals_f.append(max_single_notional_f if b_lv >= max_single_notional_f else b_lv)

    cum_raw_steps_f = 0.0
    prev_q_steps = 0

    occupied = occupied_levels or ()
    lot_prices = open_lot_prices or ()
    dedup_frac_val = config.price_dedup_gap_frac
    dedup_frac = _cached_dec(_cache, dedup_frac_val) if dedup_frac_val > 0 else Decimal("0")
    dedup_frac_f = float(dedup_frac) if dedup_frac > 0 else 0.0
    has_dedup = dedup_frac > 0
    lot_prices_f = [float(ep) for ep in lot_prices] if (has_dedup and growth > 0.0 and lot_prices) else ()
    used = Decimal("0")

    max_below: Decimal | None = None
    min_above: Decimal | None = None
    track_bounds = _out_bounds is not None

    if growth > 0.0:
        l_key = (anchor, delta, config.first_level_offset_pct, growth, config.max_levels, config.grid_bottom_drawdown, tick)
        ladder = None
        if _cache is not None:
            ladder = _cache.get("_ladder") if _cache.get("_ladder_key") == l_key else None
        if ladder is None:
            min_bid_floor = (
                anchor * (Decimal("1") - _cached_dec(_cache, config.grid_bottom_drawdown))
                if config.grid_bottom_drawdown is not None and config.grid_bottom_drawdown > 0
                else Decimal("0")
            )
            first_gap = (
                max(delta, anchor * _cached_dec(_cache, config.first_level_offset_pct))
                if config.first_level_offset_pct > 0
                else delta
            )
            g_dec = _cached_dec(_cache, growth)
            one_plus_g = Decimal("1") + g_dec
            cum_offset = Decimal("0")
            step_k = delta
            q_step_exp = Decimal("0.000001")
            ladder = []
            for level in range(1, config.max_levels + 1):
                if level == 1:
                    cum_offset = first_gap
                    cur_step = delta
                else:
                    cum_offset += step_k
                    cur_step = step_k
                raw_price = anchor - cum_offset
                step_k = (step_k * one_plus_g).quantize(q_step_exp)
                bid = quantize_down(raw_price, tick)
                if bid <= 0:
                    break
                if min_bid_floor > 0 and bid < min_bid_floor:
                    break
                ladder.append((level, bid, cur_step, float(bid), float(cur_step)))
            if _cache is not None:
                _cache["_ladder_key"] = l_key
                _cache["_ladder"] = ladder

        broke_budget = False
        break_total: Decimal | None = None
        for level, bid, cur_step, bid_f, cur_step_f in ladder:
            if use_weighted:
                if s_guard_ok and not broke_budget and raw_weights is not None:
                    w_lv = raw_weights[level - 1]
                    if w_lv * scale_over_norm >= max_single_notional_f:
                        any_capped = True
                    if w_lv > w_max:
                        w_max = w_lv
                notional_lv_f = level_notionals_f[level - 1]
                if notional_lv_f <= 0.0 or bid_f <= 0.0:
                    lvl_qty = Decimal("0")
                    if s_guard_ok and not broke_budget:
                        s_guard_ok = False
                else:
                    q_raw_steps = (notional_lv_f / bid_f) / step_f
                    if cum_quant:
                        cum_raw_steps_f += q_raw_steps
                        unbiased_q = int(math.floor(cum_raw_steps_f + 0.5 + 1e-12)) if cum_raw_steps_f > 1e-12 else 0
                        if level == 1 and cum_raw_steps_f > 1e-12 and unbiased_q < 1:
                            new_q_steps = 1
                        else:
                            new_q_steps = max(prev_q_steps, unbiased_q)
                        prev_before = prev_q_steps
                        diff_steps = new_q_steps - prev_q_steps
                        lvl_qty = Decimal(diff_steps) * step if diff_steps > 0 else Decimal("0")
                        if (
                            min_not_floor
                            and diff_steps > 0
                            and (lvl_qty < min_qty or lvl_qty * bid < min_notional)
                        ):
                            min_for_not = quantize_up(min_notional / bid, step)
                            floor_q = max(min_qty, min_for_not)
                            if floor_q * bid <= max_single_notional:
                                if not broke_budget:
                                    any_floored = True
                                lvl_qty = floor_q
                        if lvl_qty > 0 and lvl_qty * bid > max_single_notional:
                            # 前序延迟步长累积到本档后仍须服从单笔名义上限
                            lvl_qty = quantize_down(max_single_notional / bid, step)
                            if not broke_budget:
                                any_capped = True
                        prev_q_steps = new_q_steps
                        if s_guard_ok and not broke_budget and raw_weights is not None:
                            c_lv = (raw_weights[level - 1] / bid_f) / step_f
                            cum_c += c_lv
                            if cum_c > 0.0 and new_q_steps > 0:
                                if new_q_steps == 1 and (level == 1 or prev_before == 1):
                                    lo_i = (1e-12 + s_eps) / cum_c if level == 1 else 0.0
                                    hi_i = (1.5 - 1e-12 - s_eps) / cum_c
                                else:
                                    lo_i = (new_q_steps - 0.5 - 1e-12 + s_eps) / cum_c
                                    hi_i = (new_q_steps + 0.5 - 1e-12 - s_eps) / cum_c
                                if lo_i > s_lo:
                                    s_lo = lo_i
                                if hi_i < s_hi:
                                    s_hi = hi_i
                            else:
                                s_guard_ok = False
                    else:
                        q_steps = int(math.floor(q_raw_steps + 1e-12))
                        lvl_qty = Decimal(q_steps) * step
                        if s_guard_ok and not broke_budget and raw_weights is not None:
                            c_lv = (raw_weights[level - 1] / bid_f) / step_f
                            if c_lv > 0.0:
                                lo_i = (q_steps - 1e-12 + s_eps) / c_lv
                                hi_i = (q_steps + 1.0 - 1e-12 - s_eps) / c_lv
                                if lo_i > s_lo:
                                    s_lo = lo_i
                                if hi_i < s_hi:
                                    s_hi = hi_i
                            else:
                                s_guard_ok = False
                        if (
                            min_not_floor
                            and q_raw_steps > 0.0
                            and (lvl_qty < min_qty or lvl_qty * bid < min_notional)
                        ):
                            if not broke_budget:
                                any_floored = True
                            min_for_not = quantize_up(min_notional / bid, step)
                            floor_q = max(min_qty, min_for_not)
                            if floor_q * bid <= max_single_notional:
                                lvl_qty = floor_q
            else:
                lvl_qty = qty

            if bid >= eff_ceiling:
                if track_bounds and (min_above is None or bid < min_above):
                    min_above = bid
                continue
            if track_bounds and (max_below is None or bid > max_below):
                max_below = bid
            if broke_budget:
                continue
            if not has_dedup and level in occupied:
                continue
            if lvl_qty < min_qty or lvl_qty * bid < min_notional:
                if use_weighted or config.fixed_qty is not None or not config.min_order_notional_floor:
                    continue
                lvl_qty = quantize_up(max(min_qty, min_notional / bid), step)
                if lvl_qty * bid > max_single_notional:
                    continue
            if has_dedup and lot_prices_f:
                dedup_gap_f = cur_step_f * dedup_frac_f
                dup = False
                for ep_f in lot_prices_f:
                    if abs(bid_f - ep_f) < dedup_gap_f:
                        dup = True
                        break
                if dup:
                    continue
            order_notional = lvl_qty * bid
            if used + order_notional > remaining_budget:
                if track_bounds:
                    if not broke_budget:
                        break_total = used + order_notional
                    broke_budget = True
                    continue
                break
            result.levels.append(GridLevel(level=level, price=bid, qty=lvl_qty, spacing=cur_step))
            used += order_notional
    else:
        min_bid_floor = (
            anchor * (Decimal("1") - _cached_dec(_cache, config.grid_bottom_drawdown))
            if config.grid_bottom_drawdown is not None and config.grid_bottom_drawdown > 0
            else Decimal("0")
        )
        first_gap = (
            max(delta, anchor * _cached_dec(_cache, config.first_level_offset_pct))
            if config.first_level_offset_pct > 0
            else delta
        )
        dedup_gap = delta * dedup_frac if has_dedup else Decimal("0")
        start_level = 1
        if not use_weighted and (anchor - first_gap) > eff_ceiling and delta > 0:
            skip_above = int(((anchor - first_gap) - eff_ceiling) // delta) + 1
            if skip_above > 1:
                start_level = skip_above
                if track_bounds:
                    prev_bid = quantize_down(anchor - first_gap - delta * (start_level - 2), tick)
                    if prev_bid >= eff_ceiling and prev_bid > 0 and (min_bid_floor <= 0 or prev_bid >= min_bid_floor):
                        min_above = prev_bid
        broke_budget = False
        break_total = None
        for level in range(start_level, config.max_levels + 1):
            raw_price = anchor - first_gap - delta * (level - 1)
            bid = quantize_down(raw_price, tick)
            if bid <= 0:
                break
            if min_bid_floor > 0 and bid < min_bid_floor:
                break
            if use_weighted:
                if s_guard_ok and not broke_budget and raw_weights is not None:
                    w_lv = raw_weights[level - 1]
                    if w_lv * scale_over_norm >= max_single_notional_f:
                        any_capped = True
                    if w_lv > w_max:
                        w_max = w_lv
                notional_lv_f = level_notionals_f[level - 1]
                bid_f = float(bid)
                if notional_lv_f <= 0.0 or bid_f <= 0.0:
                    lvl_qty = Decimal("0")
                    if s_guard_ok and not broke_budget:
                        s_guard_ok = False
                else:
                    q_raw_steps = (notional_lv_f / bid_f) / step_f
                    if cum_quant:
                        cum_raw_steps_f += q_raw_steps
                        unbiased_q = int(math.floor(cum_raw_steps_f + 0.5 + 1e-12)) if cum_raw_steps_f > 1e-12 else 0
                        if level == 1 and cum_raw_steps_f > 1e-12 and unbiased_q < 1:
                            new_q_steps = 1
                        else:
                            new_q_steps = max(prev_q_steps, unbiased_q)
                        prev_before = prev_q_steps
                        diff_steps = new_q_steps - prev_q_steps
                        lvl_qty = Decimal(diff_steps) * step if diff_steps > 0 else Decimal("0")
                        if (
                            min_not_floor
                            and diff_steps > 0
                            and (lvl_qty < min_qty or lvl_qty * bid < min_notional)
                        ):
                            min_for_not = quantize_up(min_notional / bid, step)
                            floor_q = max(min_qty, min_for_not)
                            if floor_q * bid <= max_single_notional:
                                if not broke_budget:
                                    any_floored = True
                                lvl_qty = floor_q
                        if lvl_qty > 0 and lvl_qty * bid > max_single_notional:
                            # 前序延迟步长累积到本档后仍须服从单笔名义上限
                            lvl_qty = quantize_down(max_single_notional / bid, step)
                            if not broke_budget:
                                any_capped = True
                        prev_q_steps = new_q_steps
                        if s_guard_ok and not broke_budget and raw_weights is not None:
                            c_lv = (raw_weights[level - 1] / bid_f) / step_f
                            cum_c += c_lv
                            if cum_c > 0.0 and new_q_steps > 0:
                                if new_q_steps == 1 and (level == 1 or prev_before == 1):
                                    lo_i = (1e-12 + s_eps) / cum_c if level == 1 else 0.0
                                    hi_i = (1.5 - 1e-12 - s_eps) / cum_c
                                else:
                                    lo_i = (new_q_steps - 0.5 - 1e-12 + s_eps) / cum_c
                                    hi_i = (new_q_steps + 0.5 - 1e-12 - s_eps) / cum_c
                                if lo_i > s_lo:
                                    s_lo = lo_i
                                if hi_i < s_hi:
                                    s_hi = hi_i
                            else:
                                s_guard_ok = False
                    else:
                        q_steps = int(math.floor(q_raw_steps + 1e-12))
                        lvl_qty = Decimal(q_steps) * step
                        if s_guard_ok and not broke_budget and raw_weights is not None:
                            c_lv = (raw_weights[level - 1] / bid_f) / step_f
                            if c_lv > 0.0:
                                lo_i = (q_steps - 1e-12 + s_eps) / c_lv
                                hi_i = (q_steps + 1.0 - 1e-12 - s_eps) / c_lv
                                if lo_i > s_lo:
                                    s_lo = lo_i
                                if hi_i < s_hi:
                                    s_hi = hi_i
                            else:
                                s_guard_ok = False
                        if (
                            min_not_floor
                            and q_raw_steps > 0.0
                            and (lvl_qty < min_qty or lvl_qty * bid < min_notional)
                        ):
                            if not broke_budget:
                                any_floored = True
                            min_for_not = quantize_up(min_notional / bid, step)
                            floor_q = max(min_qty, min_for_not)
                            if floor_q * bid <= max_single_notional:
                                lvl_qty = floor_q
            else:
                lvl_qty = qty

            # 买单必须严格低于当前参考价/市价，避免 post-only 被拒或变成 taker
            if bid >= eff_ceiling:
                if track_bounds and (min_above is None or bid < min_above):
                    min_above = bid
                continue
            if track_bounds and (max_below is None or bid > max_below):
                max_below = bid
            if broke_budget:
                continue
            if not has_dedup and level in occupied:
                continue
            if lvl_qty < min_qty or lvl_qty * bid < min_notional:
                if use_weighted or config.fixed_qty is not None or not config.min_order_notional_floor:
                    continue
                lvl_qty = quantize_up(max(min_qty, min_notional / bid), step)
                if lvl_qty * bid > max_single_notional:
                    continue
            if dedup_gap > 0 and lot_prices:
                dup = False
                for ep in lot_prices:
                    if abs(bid - ep) < dedup_gap:
                        dup = True
                        break
                if dup:
                    continue
            order_notional = lvl_qty * bid
            if used + order_notional > remaining_budget:
                if track_bounds:
                    if not broke_budget:
                        break_total = used + order_notional
                    broke_budget = True
                    continue
                break
            result.levels.append(GridLevel(level=level, price=bid, qty=lvl_qty, spacing=delta))
            used += order_notional

    if track_bounds:
        _out_bounds[:] = [max_below, min_above]
    if _out_s_guard is not None:
        if track_guard and s_guard_ok and not any_capped and not any_floored and s_lo < s_hi:
            _out_s_guard["valid"] = True
            _out_s_guard["s_lo"] = s_lo
            _out_s_guard["s_hi"] = s_hi
            _out_s_guard["w_norm"] = w_norm
            _out_s_guard["w_max"] = w_max
            _out_s_guard["used"] = used
            _out_s_guard["break_total"] = break_total
            _out_s_guard["pos_notional"] = position_notional
            _out_s_guard["raw_weights"] = raw_weights
            _out_s_guard["eff_d"] = float(eff_d)
        else:
            _out_s_guard["valid"] = False
    return result
