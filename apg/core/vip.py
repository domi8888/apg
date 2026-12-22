"""Fee & VIP benefit model (doc section 15.5)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from apg.core.config import VipConfig, VipTier


@dataclass
class _VolumeRecord:
    ts: datetime
    notional: Decimal


class VipModel:
    def __init__(self, config: VipConfig | None = None) -> None:
        self.config = config or VipConfig()
        self._tiers = sorted(self.config.tiers, key=lambda t: t.volume_30d_threshold)
        self._records: list[_VolumeRecord] = []
        self.total_volume = Decimal("0")
        self.total_fees = Decimal("0")

    def tier_for_volume(self, volume_30d: Decimal) -> VipTier:
        chosen = self._tiers[0]
        for tier in self._tiers:
            if volume_30d >= tier.volume_30d_threshold:
                chosen = tier
            else:
                break
        return chosen

    def next_tier(self, volume_30d: Decimal) -> VipTier | None:
        current = self.tier_for_volume(volume_30d)
        idx = self._tiers.index(current)
        if idx + 1 < len(self._tiers):
            return self._tiers[idx + 1]
        return None

    def record_fill(self, ts: datetime, notional: Decimal, fee: Decimal = Decimal("0")) -> None:
        self._records.append(_VolumeRecord(ts=ts, notional=notional))
        self.total_volume += notional
        self.total_fees += fee

    def volume_in_window(self, now: datetime) -> Decimal:
        start = now - timedelta(days=self.config.window_days)
        return sum((r.notional for r in self._records if r.ts > start), Decimal("0"))

    def vip_benefit(
        self,
        volume_30d: Decimal,
        projected_cycle_volume: Decimal | None = None,
    ) -> Decimal:
        """Expected fee saving over the next maintenance cycle, only if next tier is reached."""
        current = self.tier_for_volume(volume_30d)
        nxt = self.next_tier(volume_30d)
        if nxt is None:
            return Decimal("0")
        projected = volume_30d if projected_cycle_volume is None else projected_cycle_volume
        if projected < nxt.volume_30d_threshold:
            return Decimal("0")
        saving_rate = current.maker_fee_rate - nxt.maker_fee_rate
        if saving_rate <= 0:
            return Decimal("0")
        return projected * saving_rate

    def net_benefit(
        self,
        grid_profit: Decimal,
        trading_fees: Decimal,
        execution_cost: Decimal,
        volume_30d: Decimal,
        projected_cycle_volume: Decimal | None = None,
    ) -> Decimal:
        return (
            grid_profit
            - trading_fees
            - execution_cost
            + self.vip_benefit(volume_30d, projected_cycle_volume)
        )
