"""Pydantic configuration for APG V1.6. Every strategy parameter lives here."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator


class InstrumentConfig(BaseModel):
    symbol: str = "BTCUSDC-PERP.BINANCE"
    venue: str = "BINANCE"
    quote_currency: str = "USDC"
    tick_size: Decimal = Field(default=Decimal("0.1"), gt=0)
    step_size: Decimal = Field(default=Decimal("0.001"), gt=0)
    min_qty: Decimal = Decimal("0.001")
    min_notional: Decimal = Decimal("50")  # 已确认 BTCUSDC 永续最小名义 50 USDC
    maker_fee_rate: Decimal = Decimal("0")
    taker_fee_rate: Decimal = Decimal("0")
    leverage: int = 3
    margin_mode: Literal["isolated", "cross"] = "isolated"
    maintenance_margin_rate: Decimal = Field(default=Decimal("0.005"), ge=0, lt=1)


class IndicatorConfig(BaseModel):
    indicator_timeframe: Literal["1m", "5m", "15m"] = "5m"
    atr_period: int = 14
    ewma_lambda: float = 0.94
    vol_percentile_window: int = 8640
    ema_fast: int = 20
    ema_slow: int = 50
    adx_period: int = 14
    slope_lookback: int = 10
    reference_price_mode: Literal["close", "ema"] = "ema"
    reference_ema_period: int = 5
    # V8 慢速日度实现波动率周期（按指标 K 线根数；5m 下 2016 根 = 7 天，用于跨品种无量纲缩放）
    slow_vol_bars: int = 2016
    # V8.2 稳健慢波动率：用日度 RV 的分位数（默认中位数）替代 EWMA，避免崩盘后 30 日方差宿醉
    slow_vol_robust_enabled: bool = False
    slow_vol_robust_quantile: float = 0.5
    slow_vol_robust_scale: float = 1.0
    slow_vol_robust_mode: Literal["replace", "cap"] = "replace"
    slow_vol_robust_scope: Literal["spacing_detach", "spacing", "detach"] = "spacing_detach"

    @property
    def timeframe_minutes(self) -> int:
        return {"1m": 1, "5m": 5, "15m": 15}[self.indicator_timeframe]


class RegimeConfig(BaseModel):
    adx_trend_enter: float = 25.0
    adx_trend_exit: float = 20.0
    slope_enter: float = 0.15
    slope_exit: float = 0.05
    vol_high_pct: float = 0.8
    vol_extreme_pct: float = 0.95
    min_duration_bars: int = 3
    extreme_confirm_bars: int = 2
    spacing_factor_range: float = 1.0
    spacing_factor_up: float = 1.2
    spacing_factor_down: float = 1.3
    spacing_factor_high_vol: float = 1.5
    spacing_factor_extreme: float = 2.0
    buy_factor_range: float = 1.0
    buy_factor_up: float = 0.5
    buy_factor_down: float = 0.5
    buy_factor_high_vol: float = 0.5
    buy_factor_extreme: float = 0.0


class GridConfig(BaseModel):
    k_atr: float = 0.8
    # 仅用于基准对照（固定间距网格）：设置后忽略 ATR，间距固定为 price * fixed_delta_pct
    fixed_delta_pct: float | None = None
    delta_min_pct: float = 0.0
    delta_max_pct: float = 0.03
    delta_min_spread_mult: float = 3.0
    avg_spread_window_minutes: int = 1440
    backtest_spread_bps: float = 1.0
    delta_min_ticks: int = 5
    c_long: float = 0.1
    max_levels: int = 10
    beta: float = 2.0
    inventory_decay: bool = True
    # 库存驱动间距扩展：Δ 乘 (1 + inv_spacing_mult * I^inv_spacing_power)
    inv_spacing_mult: float = 0.0
    inv_spacing_power: float = 1.0
    # 渐进/几何间距增长率（每深一档步长乘 (1+g)，0 表示等距；风险预算公式自动按总跌幅 D 归一化）
    level_spacing_growth: float = 0.0
    # True 时按未扩距前的 delta_base 计算 q_notional，使库存扩距真正拉深兜底跌幅
    sizing_uses_base_delta: bool = False
    # True 时当 qty_raw > 0 且剩余预算足够，兜底取整到满足 min_notional 的最小手数，防止被取整归零；
    # weighted + cumulative_quantization 路径同样生效（已分配正步长但低于 min_notional 的档位向上兜底，受单笔上限约束）
    min_order_notional_floor: bool = False
    # 价格区间去重：候选买价与任一未平仓 Lot 建仓价距离 < price_dedup_gap_frac * delta 时跳过
    price_dedup_gap_frac: float = 0.0
    # V3 执行与定量增强（默认关闭以保持 V1/V2 完全向后兼容）
    # True 时买单上限按 min(ref_price, last_close) 过滤，避免 5m 参考价滞后造成 post-only (GTX) 拒单
    post_only_use_market_price: bool = False
    # True 时用“第 1 档保底 1 步长 + 后续档位无偏半步长误差扩散累积量化”替代逐档向下取整，防高价静默跳过第 1 档且消除整梯队向上偏置；
    # diff_steps == 0 仍延迟到后续档位；diff_steps > 0 但低于 min_notional 时由 min_order_notional_floor 兜底
    cumulative_quantization: bool = False
    # 逐档名义权重系数 w_k = level_weight_factor^(k-1)（<1 近场加码提周转，=1 等权，>1 温和补仓摊薄均价）
    level_weight_factor: float = 1.0
    # 双层网格近场档数与权重倍数（>0 时前 near_field_levels 档权重乘 near_field_weight_mult，全梯队仍按总预算归一化）
    near_field_levels: int = 0
    near_field_weight_mult: float = 1.0
    # V4 纯做多网格增强（默认关闭，保持 V1-V3 100% 向后兼容）
    # True 时风险预算基数锚定 max(equity, initial_equity + realized_pnl) 并按已用持仓成本扣减，避免底部浮亏自动缩单且实现利润滚存复利
    budget_uses_realized_equity: bool = False
    # True 时根据日度波动率与慢均线多空通道动态伸缩网格覆盖深度 D_t ∈ [dynamic_d_min, dynamic_d_max]
    dynamic_stress_drawdown_enabled: bool = False
    dynamic_d_min: float = 0.075
    dynamic_d_max: float = 0.150
    dynamic_d_vol_mult: float = 3.2
    dynamic_d_bear_Bonus: float = 0.020
    # 固定每档数量（BTC）；设置后忽略风险预算公式的 q_notional 定量，只保留总预算约束
    fixed_qty: Decimal | None = None
    # 极低库存轻度加速（倒金字塔）：当库存利用率 I < low_inv_boost_max_util 时手数乘 low_inv_boost_mult，突破立即切回 1x
    low_inv_boost_max_util: float = 0.0
    low_inv_boost_mult: float = 1.0
    # True 时在 [0, low_inv_boost_max_util) 内由 low_inv_boost_mult 线性衰减到 1.0；False 为阶跃切换
    low_inv_boost_taper: bool = False
    w_grid_max: float = 2.0
    stress_drawdown: float = 0.15
    # 结构下沿跌幅：设置后 grid_bottom = anchor * (1 - grid_bottom_drawdown)，避免动态 delta 缩小时误触风控
    grid_bottom_drawdown: float | None = None
    max_single_order_notional_frac: float = 0.25
    anchor_policy: Literal["fill_anchor", "rolling", "down_only", "cycle", "fixed", "elastic", "ema_band_lower"] = "fill_anchor"
    # 仅 anchor_policy="fixed" 时生效：指定固定锚点价格（Decimal 字符串）；设置后忽略参考价与偏移，重启也强制使用该值
    fixed_anchor_price: Decimal | None = None
    # 锚点上限封顶价（非 None 时，所有非 fixed 策略初始化或上移锚点均不超过该价格）
    anchor_max_price: Decimal | None = Field(default=None, gt=0)
    # ema_band_lower 锚点下轨均线周期（按分钟计，自动按 indicator_timeframe 折算根数；默认 [60, 120, 240] = 1h/2h/4h）
    anchor_band_ema_minutes: list[int] = Field(default_factory=lambda: [60, 120, 240])
    # True 时锚点下轨取 min(*ema_band_emas, bar_close)，保证跌破均线带时首档合法且不破坏权重结构
    anchor_band_cap_by_price: bool = True
    # 牛熊过滤慢均线周期（独立于锚点三线，供 dynamic_stress_drawdown_enabled 与 asymmetric_tp_enabled 使用；5m 下 576 根 = 48h）
    trend_ema_bars: int = 576
    # 首档相对锚点的最小回踩比例（独立于后续档距 delta；0.0 时首档保持为 anchor - delta）
    first_level_offset_pct: float = 0.0
    # v6 持仓锚点管理（ema_band_lower）：持仓期间默认允许锚点随统一基准 min(EMA1h, EMA2h, EMA4h, close) 单调下移（只降不升、无市价下方人工折价）
    anchor_down_while_holding: bool = True
    # 持仓单调降锚的最小跌幅比例（相对当前锚点）与最小 Δ 倍数（两者取较大值）
    anchor_down_step_pct: float = 0.05
    anchor_down_step_delta: float = 0.0
    # 持仓连续降锚的最小冷却分钟数（防抖）
    anchor_down_cooldown_minutes: int = 60
    # V7 双池架构（活跃网格池 + 冻结解套池，默认全部关闭保持向后兼容）
    # True 时每次锚点切换递增 anchor_epoch，occupied_levels 仅统计当前 epoch 的活跃 Lot，防止旧单占坑新近场槽位
    epoch_slot_isolation: bool = False
    # True 时启用冻结解套池：脱离活跃区间的套牢单迁入解套池（仍占总预算与价格去重），清空活跃单后解锁锚点回归 ema_band_lower
    detach_pool_enabled: bool = False
    # 高位套牢迁入解套池阈值：entry_price >= target * (1 + detach_above_pct) 且持仓满 detach_min_age_hours
    detach_above_pct: float = 0.04
    detach_min_age_hours: float = 12.0
    # 低位反弹解锁阈值：target >= anchor * (1 + reanchor_up_pct) 且未隔离普通单预算占比 <= reanchor_up_max_active_frac
    reanchor_up_pct: float = 0.015
    reanchor_up_max_active_frac: float = 0.25
    # 仓位水位门控：总库存利用率 inv_util > reanchor_max_inv_util 时禁止向上解锁重锚，防满仓追高
    reanchor_max_inv_util: float = 0.65
    # 解锁重锚最小冷却分钟数
    reanchor_cooldown_minutes: int = 60
    # 解套池减压阀：当解套池名义敞口占总预算比例超过 detach_pool_throttle_util 时，活跃池买单量乘 detach_pool_throttle_mult
    detach_pool_throttle_util: float = 0.30
    detach_pool_throttle_mult: float = 0.50
    reanchor_up_when_flat: bool = True
    reanchor_up_threshold_delta: float = 1.0
    reanchor_up_offset_pct: float = 0.0
    reanchor_down_when_flat: bool = False
    reanchor_down_threshold_delta: float = 1.0
    # 部署定锚时相对参考价的下移比例（0 表示锚定在参考价）
    anchor_offset_pct: float = 0.0
    # 按日 ATR 倍数动态下移部署锚点（>0 时覆盖 anchor_offset_pct）
    anchor_offset_atr_daily: float = 0.0
    # 统一自适应间距主干：ATR × m_fill × m_regime × m_inv × m_weekend，带防抖更新
    adaptive_unified_enabled: bool = False
    # 旧版独立动态间距（保留向后兼容）：Δ_pct = clamp(spacing_vol_mult × ATR/S, min, max)
    dynamic_spacing_enabled: bool = False
    spacing_vol_mult: float = 0.30
    dynamic_delta_min_pct: float = 0.0005
    dynamic_delta_max_pct: float = 0.0020
    weekend_spacing_mult: float = 0.70
    delta_update_min_interval_min: int = 30
    delta_update_threshold: float = 0.15
    # V8 宏观逆势/回撤自适应网格护栏（默认关闭，保持 V1–V7 100% 向后兼容）
    bear_guard_enabled: bool = False
    bear_guard_start_drop_pct: float = 0.025
    bear_guard_full_drop_pct: float = 0.08
    bear_guard_dd_start: float = 0.03
    bear_guard_dd_full: float = 0.08
    bear_guard_min_buy_factor: float = 0.30
    bear_guard_max_spacing_mult: float = 1.80
    bear_guard_soft_inv_cap: float = 0.55
    bear_guard_cap_buy_factor: float = 0.20
    # V8.1 跨品种无量纲波动率归一化（基于 7 日慢波动率 sigma_slow，默认关闭保持向后兼容）
    slow_vol_spacing_mult: float = 0.0
    vol_scaled_depth_enabled: bool = False
    vol_depth_mult: float = 3.5
    vol_depth_min: float = 0.07
    vol_depth_max: float = 0.22
    detach_above_sigma_mult: float = 0.0


class ProfitConfig(BaseModel):
    k_a: float = 0.6
    k_sigma: float = 0.0
    holding_horizon_bars: int = 12
    g_min: float = 0.001
    g_max: float = 0.015
    cost_buffer: float = 0.0005
    # 止盈与建仓间距的耦合倍数：g <= mult * delta / entry - cost_buffer（V1.6 默认 1.0）
    tp_spacing_mult: float = 1.0
    # 动态止盈：g = clamp(g_min, g_max, profit_spacing_ratio × delta/entry)，与动态间距联动
    dynamic_profit_enabled: bool = False
    profit_spacing_ratio: float = 0.625
    # 分批止盈：每 trend_tp_level_mod 档的 Lot 用更高趋势止盈目标，其余用普通目标
    tiered_tp_enabled: bool = False
    trend_tp_level_mod: int = 4
    trend_tp_g: float = 0.003
    # 若 > 0，趋势档目标按 g_base * trend_tp_ratio_mult 动态放大（上限 trend_tp_g_max）
    trend_tp_ratio_mult: float = 0.0
    trend_tp_g_max: float = 0.02
    trend_tp_coupling_mult: float = 5.0
    # 留底仓 / 追涨止盈（Runner）：回踩深度达到阈值时按比例保留低位 Lot，目标价分梯队挂在锚点之上（如 45k→42k→47k）
    runner_enabled: bool = False
    runner_min_drop_pct: float = 0.015
    runner_level_mod: int = 3
    runner_max_budget_frac: float = 0.25
    runner_target_mode: Literal["anchor_plus_ladder", "fixed_gain"] = "anchor_plus_ladder"
    runner_tp_base_pct: float = 0.010
    runner_tp_step_pct: float = 0.012
    runner_tp_max_above_anchor_pct: float = 0.055
    runner_gain_pct: float = 0.060
    runner_allow_reanchor_when_only_runners: bool = True
    # V3 零亏损均价合单止盈回收（仅使用 post-only 限价卖单，合并均价之上严格正收益，绝不止损）
    basket_recycle_mode: Literal["off", "full", "top_pair"] = "off"
    basket_start_util: float = 0.25
    basket_min_lots: int = 3
    basket_keep_near_lots: int = 0
    basket_tp_base_pct: float = 0.0040
    basket_tp_util_slope: float = 0.0030
    basket_tp_min_pct: float = 0.0018
    basket_bot_per_top: int = 2
    basket_pair_max_top_lots: int = 2
    # V4 纯做多网格止盈与解锁增强（默认全部关闭）
    # 1) 涨跌通道非对称止盈：价格在慢均线上方放大止盈比吃波段，在慢均线下方收紧止盈比抓弱反弹快速脱手
    asymmetric_tp_enabled: bool = False
    tp_bull_mult: float = 1.20
    tp_bear_mult: float = 0.80
    g_min_bear: float = 0.0014
    # 2) 账龄衰减微利脱手（按整小时阶梯衰减防改单抖动，底线严格为正收益 + 费用/资金费）
    age_decay_tp_enabled: bool = False
    age_decay_start_hours: float = 18.0
    age_decay_span_hours: float = 48.0
    age_decay_floor_g: float = 0.0008
    age_decay_apply_to_runners: bool = False
    # 3) 已实现利润池独立削顶（仅动用本轮已落袋净利润的 pool_frac 补贴最高 1 张僵尸单挂 Maker 脱手，绝不伤本金、不绑架底部活格）
    profit_shave_enabled: bool = False
    profit_shave_pool_frac: float = 0.35
    profit_shave_min_age_hours: float = 16.0
    profit_shave_min_drop_pct: float = 0.008
    profit_shave_bounce_buffer_pct: float = 0.0015
    # 4) 波段 Runner 不阻塞槽位去重（允许同一价格带在深档波段单未平前继续高频循环）
    runner_ignore_in_dedup: bool = False
    # 5) 持仓期间正资金费实时摊入单笔 Lot 保本止盈底线
    accrue_funding_to_lot_tp: bool = False
    # V7 冻结解套池独立退出策略（不误伤活跃网格池，默认关闭）
    # 仅对 is_detached=True 的解套池 Lot 启用独立账龄衰减微利脱手
    detached_age_decay_enabled: bool = False
    detached_age_decay_start_hours: float = 6.0
    detached_age_decay_span_hours: float = 24.0
    detached_age_decay_floor_g: float = 0.0005
    # True 时 profit_shave 仅定向削顶冻结解套池中的最高价 Lot，绝不干扰活跃网格池
    profit_shave_detached_only: bool = False
    # 当冻结解套池非空时，活跃池盈利划入 _shave_pool 的加速倍数（上限 1.0）
    detached_shave_pool_boost_mult: float = 1.0
    # V8 趋势感知 Runner 准入 + Maker 追踪止盈（默认全部关闭）
    runner_bull_min_drop_pct: float | None = None
    runner_bull_level_mod: int | None = None
    runner_bear_max_budget_frac: float | None = None
    runner_trail_enabled: bool = False
    runner_trail_activate_pct: float = 0.015
    runner_trail_retrace_pct: float = 0.008
    runner_trail_atr_mult: float = 0.0
    runner_trail_floor_gain_pct: float = 0.004
    runner_trail_max_gain_pct: float | None = None
    runner_trail_sell_offset_pct: float = 0.0003
    runner_trail_bear_exit_gain_pct: float | None = None
    # V8 机构级 Maker 逆势库存降险（严格 post-only 限价单，默认关闭）
    derisk_enabled: bool = False
    derisk_ema_bars: int = 864
    derisk_confirm_hours: float = 0.0
    derisk_dd_trigger: float = 0.04
    derisk_high_inv_trigger: float = 0.70
    derisk_bear_dev_trigger: float = 0.035
    derisk_min_bear_dev: float = 0.015
    derisk_target_inv_util: float = 0.35
    derisk_min_lot_drop_pct: float = 0.02
    derisk_bounce_buffer_pct: float = 0.0015
    derisk_reprice_min_pct: float = 0.0025
    derisk_cooldown_minutes: int = 45
    derisk_max_lots_per_step: int = 1
    derisk_entry_buy_factor: float = 0.20
    derisk_include_runners: bool = True
    # V8.1 无量纲 Z-score / 波动率缩放模式（跨品种自适应，默认关闭保持向后兼容）
    derisk_vol_scaled: bool = False
    derisk_min_bear_z: float = 1.5
    derisk_bear_dev_z: float = 2.0
    derisk_dd_sigma_mult: float = 2.4
    derisk_dd_min: float = 0.04
    derisk_dd_max: float = 0.20
    derisk_min_lot_drop_z: float = 1.0
    runner_vol_scaled: bool = False
    runner_min_drop_sigma_mult: float = 0.45
    runner_gain_sigma_mult: float = 0.65
    runner_trail_activate_sigma_mult: float = 0.60
    runner_trail_retrace_sigma_mult: float = 0.30
    runner_trail_floor_sigma_mult: float = 0.48
    # 分层深单接针止盈放大（>0 时，属于 entry_near_count 之外的远场深单成交后，止盈率不低于该值）
    deep_entry_tp_g: float = 0.0


class FillRateConfig(BaseModel):
    enabled: bool = True
    window_minutes: int = 120
    min_sample: int = 3
    f_target_per_hour: float = 4.0
    eta: float = 0.5
    c_min: float = 0.5
    c_max: float = 2.0
    tighten_step: float = 0.10
    expand_step: float = 0.20
    cooldown_minutes: int = 30
    hot_inventory_utilization: float = 0.5
    hot_expand_multiplier: float = 1.5
    count_fills: Literal["all", "entries"] = "all"
    min_profit_floor_rate: float | None = None
    # True 时，完整观测窗之后若成交低于 min_sample（含 0 成交/周末）仍允许缓慢收紧间距
    allow_low_fill_tighten: bool = False


class ExecutionConfig(BaseModel):
    reprice_threshold_delta_frac: float = 0.25
    min_modify_interval_sec: int = 10
    latency_sec: float = Field(default=1.0, ge=0, allow_inf_nan=False)
    qty_change_tolerance_steps: int = 0
    # 相对数量比例改单容差（与 qty_change_tolerance_steps 取大值，解决低价山寨币按绝对步数频繁撤改单；默认 0.0 保持向后兼容）
    qty_change_tolerance_frac: float = 0.0
    # 退出单价格相对改单容差比例（如 0.0005 表示 5bps 内不撤改单；默认 0.0 严格价差相等保持向后兼容）
    exit_reprice_threshold_pct: float = 0.0
    # 同时活跃的买单数量上限（None 表示不限制，只受 max_levels/预算约束）
    max_active_entries: int | None = 10
    # 同时活跃的止盈卖单数量上限（None 表示每个活跃 Lot 都可挂一张）
    max_active_tp: int | None = 10
    # 超过止盈单上限时优先给哪些 Lot 挂单：目标价最低 / 最早建仓
    tp_priority: Literal["lowest_target", "oldest", "highest_cost"] = "lowest_target"
    # 库存偏斜：util 从 skew_start_util 到 skew_full_util，跳过更多近端档位并减少活跃买单数
    skew_enabled: bool = False
    skew_start_util: float = 0.40
    skew_full_util: float = 0.90
    skew_max_skip_levels: int = 5
    skew_min_entry_factor: float = 0.40
    # 合并止盈：把选中的活跃 Lot 中目标价相差不超过 tol 的合并成一张卖单（卖价取组内最高目标价）
    tp_aggregate_enabled: bool = False
    tp_aggregate_tol_pct: float = 0.0015
    # 分层止盈/分层开仓：保留最近的 near_count 张密集单（近场周转），其余槽位按最小价格间隔拉开
    # 用于避免一张大阳线/大阴线把同一价格带的活跃单一次扫光
    tp_near_count: int = 5
    tp_min_gap_pct: float = 0.005
    entry_near_count: int = 5
    entry_min_gap_pct: float = 0.005
    # 快速行情后的重挂保护：急涨/急跌打掉挂单后暂停补买单，等回踩/稳定后再分批补
    fast_move_guard: bool = True
    fast_move_lookback_sec: int = 60
    fast_move_pct: float = 0.004
    rearm_pullback_pct: float = 0.002
    rearm_stable_sec: int = 120
    rearm_max_pause_sec: int = 600
    rearm_levels_per_bar: int = 2
    # 净库存增加速度限速（15m/1h 内 买入笔数 - 卖出笔数 >= 上限 时暂停买单；震荡双向买卖不误杀）
    max_net_buy_per_15m: int = 0
    max_net_buy_per_1h: int = 0
    # True 时，急跌重挂保护（fast_move_guard）期间仅暂停浅单（entry_near_count），保留远场深单接针
    guard_keep_deep_entries: bool = False


class SellDelayConfig(BaseModel):
    enabled: bool = True
    fast_rise_bars: int = 3
    fast_rise_atr_mult: float = 1.5
    adx_min: float = 25.0
    pullback_atr_frac: float = 0.5
    max_wait_minutes: int = 60


class RiskConfig(BaseModel):
    max_quote_age_sec: int = Field(default=15, gt=0)
    bar_grace_sec: int = Field(default=15, ge=0)
    warning_inventory_utilization: float = 0.75
    high_risk_inventory_utilization: float = 1.0
    warning_vol_percentile: float = 0.8
    high_risk_vol_percentile: float = 0.95
    # 若 > 0，extreme_vol 仅在 atr_ratio >= 该绝对阈值时才触发 HIGH_RISK（避免平静转正常波动误停机）
    extreme_vol_min_atr_ratio: float = 0.0
    warning_available_margin_ratio: float = 0.35
    min_available_margin_ratio: float = 0.20
    liq_distance_emergency_atr: float = 1.0
    full_fill_liq_buffer_atr: float = 1.0
    warning_buy_factor: float = 0.5
    max_drawdown_pct: float | None = None


class VipTier(BaseModel):
    level: str = "VIP0"
    volume_30d_threshold: Decimal = Decimal("0")
    maker_fee_rate: Decimal = Decimal("0")


class VipConfig(BaseModel):
    tiers: list[VipTier] = Field(
        default_factory=lambda: [VipTier(level="VIP0", volume_30d_threshold=Decimal("0"), maker_fee_rate=Decimal("0"))]
    )
    window_days: int = 30
    cycle_days: int = 30


class APGConfig(BaseModel):
    strategy_id: str = "apg-v1"
    initial_equity: Decimal = Decimal("10000")
    instrument: InstrumentConfig = Field(default_factory=InstrumentConfig)
    indicators: IndicatorConfig = Field(default_factory=IndicatorConfig)
    regime: RegimeConfig = Field(default_factory=RegimeConfig)
    grid: GridConfig = Field(default_factory=GridConfig)
    profit: ProfitConfig = Field(default_factory=ProfitConfig)
    fill_rate: FillRateConfig = Field(default_factory=FillRateConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    sell_delay: SellDelayConfig = Field(default_factory=SellDelayConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    vip: VipConfig = Field(default_factory=VipConfig)

    @model_validator(mode="after")
    def _validate_consistency(self) -> "APGConfig":
        # 间距下限必须能容纳最低利润目标 + 成本缓冲，否则每个 Lot 都会被耦合约束压到 g_min 以下
        if self.profit.g_min + self.profit.cost_buffer >= 0.05:
            raise ValueError("profit.g_min + cost_buffer is unreasonably large")
        if self.grid.k_atr <= 0:
            raise ValueError("grid.k_atr must be > 0")
        if self.grid.fixed_anchor_price is not None and self.grid.fixed_anchor_price <= 0:
            raise ValueError("grid.fixed_anchor_price must be > 0")
        if self.grid.trend_ema_bars <= 0:
            raise ValueError("grid.trend_ema_bars must be > 0")
        if not (0.0 <= self.grid.first_level_offset_pct < 0.2):
            raise ValueError("grid.first_level_offset_pct must be in [0, 0.2)")
        if self.grid.anchor_down_step_pct < 0.0:
            raise ValueError("grid.anchor_down_step_pct must be >= 0")
        if self.grid.anchor_down_step_delta < 0.0:
            raise ValueError("grid.anchor_down_step_delta must be >= 0")
        if self.grid.anchor_down_cooldown_minutes < 0:
            raise ValueError("grid.anchor_down_cooldown_minutes must be >= 0")
        if self.grid.anchor_policy == "ema_band_lower":
            if not self.grid.anchor_band_ema_minutes or any(m <= 0 for m in self.grid.anchor_band_ema_minutes):
                raise ValueError("grid.anchor_band_ema_minutes must be a non-empty list of positive integers")
        if self.grid.detach_pool_enabled:
            if self.grid.price_dedup_gap_frac <= 0.0:
                raise ValueError("grid.price_dedup_gap_frac must be > 0 when grid.detach_pool_enabled=True")
            if not (0.0 < self.grid.detach_above_pct < 0.5):
                raise ValueError("grid.detach_above_pct must be in (0, 0.5)")
            if not (0.0 < self.grid.reanchor_up_pct < 0.5):
                raise ValueError("grid.reanchor_up_pct must be in (0, 0.5)")
            if not (0.0 <= self.grid.reanchor_max_inv_util <= 1.0):
                raise ValueError("grid.reanchor_max_inv_util must be in [0, 1]")
            if not (0.0 <= self.grid.detach_pool_throttle_mult <= 1.0):
                raise ValueError("grid.detach_pool_throttle_mult must be in [0, 1]")
        if self.profit.detached_shave_pool_boost_mult < 1.0:
            raise ValueError("profit.detached_shave_pool_boost_mult must be >= 1.0")
        if self.grid.bear_guard_enabled:
            if not (0.0 <= self.grid.bear_guard_start_drop_pct < self.grid.bear_guard_full_drop_pct <= 0.5):
                raise ValueError("grid.bear_guard start/full drop pct invalid")
            if self.grid.bear_guard_dd_start > 0 and self.grid.bear_guard_dd_full <= self.grid.bear_guard_dd_start:
                raise ValueError("grid.bear_guard_dd_full must be > bear_guard_dd_start")
            if not (0.0 < self.grid.bear_guard_min_buy_factor <= 1.0):
                raise ValueError("grid.bear_guard_min_buy_factor must be in (0, 1]")
            if self.grid.bear_guard_max_spacing_mult < 1.0:
                raise ValueError("grid.bear_guard_max_spacing_mult must be >= 1.0")
            if not (0.0 <= self.grid.bear_guard_soft_inv_cap <= 1.0):
                raise ValueError("grid.bear_guard_soft_inv_cap must be in [0, 1]")
            if not (0.0 < self.grid.bear_guard_cap_buy_factor <= 1.0):
                raise ValueError("grid.bear_guard_cap_buy_factor must be in (0, 1]")
        if self.profit.runner_bear_max_budget_frac is not None:
            if not (0.0 <= self.profit.runner_bear_max_budget_frac <= self.profit.runner_max_budget_frac + 1e-12):
                raise ValueError("profit.runner_bear_max_budget_frac must be in [0, runner_max_budget_frac]")
        if self.profit.runner_trail_enabled:
            if self.profit.runner_trail_activate_pct <= 0.0:
                raise ValueError("profit.runner_trail_activate_pct must be > 0")
            if self.profit.runner_trail_retrace_pct <= 0.0:
                raise ValueError("profit.runner_trail_retrace_pct must be > 0")
            if self.profit.runner_trail_floor_gain_pct < 0.0:
                raise ValueError("profit.runner_trail_floor_gain_pct must be >= 0")
            if self.profit.runner_trail_sell_offset_pct < 0.0:
                raise ValueError("profit.runner_trail_sell_offset_pct must be >= 0")
        if self.profit.derisk_enabled:
            if self.profit.derisk_ema_bars <= 0:
                raise ValueError("profit.derisk_ema_bars must be > 0")
            if self.profit.derisk_confirm_hours < 0.0:
                raise ValueError("profit.derisk_confirm_hours must be >= 0")
            if not (0.0 < self.profit.derisk_dd_trigger < 0.5):
                raise ValueError("profit.derisk_dd_trigger must be in (0, 0.5)")
            if not (0.0 <= self.profit.derisk_target_inv_util < 1.0):
                raise ValueError("profit.derisk_target_inv_util must be in [0, 1)")
            if not (0.0 <= self.profit.derisk_entry_buy_factor <= 1.0):
                raise ValueError("profit.derisk_entry_buy_factor must be in [0, 1]")
            if self.profit.derisk_max_lots_per_step < 1:
                raise ValueError("profit.derisk_max_lots_per_step must be >= 1")
            if self.profit.derisk_bounce_buffer_pct < 0.0:
                raise ValueError("profit.derisk_bounce_buffer_pct must be >= 0")
        if self.indicators.slow_vol_bars <= 1:
            raise ValueError("indicators.slow_vol_bars must be > 1")
        if self.indicators.slow_vol_robust_enabled:
            if not (0.0 < self.indicators.slow_vol_robust_quantile <= 1.0):
                raise ValueError("indicators.slow_vol_robust_quantile must be in (0, 1]")
            if self.indicators.slow_vol_robust_scale <= 0.0:
                raise ValueError("indicators.slow_vol_robust_scale must be > 0")
        if self.grid.vol_scaled_depth_enabled:
            if not (0.01 <= self.grid.vol_depth_min < self.grid.vol_depth_max <= 0.6):
                raise ValueError("grid.vol_depth_min/max invalid")
            if self.grid.vol_depth_mult <= 0.0:
                raise ValueError("grid.vol_depth_mult must be > 0")
        if not (0.0 <= self.grid.low_inv_boost_max_util <= 1.0):
            raise ValueError("grid.low_inv_boost_max_util must be in [0, 1]")
        if self.grid.low_inv_boost_mult < 1.0:
            raise ValueError("grid.low_inv_boost_mult must be >= 1.0")
        if not (0 < self.fill_rate.c_min <= 1.0 <= self.fill_rate.c_max):
            raise ValueError("fill_rate requires c_min <= 1 <= c_max")
        if self.risk.warning_inventory_utilization > self.risk.high_risk_inventory_utilization:
            raise ValueError("warning utilization must be <= high risk utilization")
        if self.instrument.leverage < 1:
            raise ValueError("leverage must be >= 1")
        return self
