from datetime import datetime, timedelta, timezone
from decimal import Decimal

from apg.core.config import VipConfig, VipTier
from apg.core.vip import VipModel

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _config():
    return VipConfig(
        tiers=[
            VipTier(level="VIP0", volume_30d_threshold=Decimal("0"), maker_fee_rate=Decimal("0.0002")),
            VipTier(level="VIP1", volume_30d_threshold=Decimal("100000"), maker_fee_rate=Decimal("0.0001")),
            VipTier(level="VIP2", volume_30d_threshold=Decimal("500000"), maker_fee_rate=Decimal("0")),
        ]
    )


def test_tier_lookup():
    m = VipModel(_config())
    assert m.tier_for_volume(Decimal("0")).level == "VIP0"
    assert m.tier_for_volume(Decimal("99999")).level == "VIP0"
    assert m.tier_for_volume(Decimal("100000")).level == "VIP1"
    assert m.tier_for_volume(Decimal("10")).level == "VIP0"
    assert m.tier_for_volume(Decimal("10")).level == "VIP0"
    assert m.next_tier(Decimal("0")).level == "VIP1"
    assert m.next_tier(Decimal("500000")) is None


def test_volume_window():
    m = VipModel(_config())
    m.record_fill(T0 - timedelta(days=40), Decimal("1000"))
    m.record_fill(T0 - timedelta(days=1), Decimal("500"))
    m.record_fill(T0, Decimal("200"))
    assert m.volume_in_window(T0) == Decimal("700")
    assert m.total_volume == Decimal("1700")


def test_vip_benefit_only_when_next_tier_reached():
    m = VipModel(_config())
    # volume 100000 -> VIP1; projected 200000 reaches VIP2 (500000)? no -> 0
    assert m.vip_benefit(Decimal("100000"), Decimal("200000")) == Decimal("0")
    # projected 500000 -> saving = 0.0001 - 0 = 0.0001 * 500000 = 50
    assert m.vip_benefit(Decimal("100000"), Decimal("500000")) == Decimal("50")
    # not reaching next tier -> 0
    assert m.vip_benefit(Decimal("1000"), Decimal("50000")) == Decimal("0")


def test_net_benefit_formula():
    m = VipModel(_config())
    nb = m.net_benefit(
        grid_profit=Decimal("100"),
        trading_fees=Decimal("10"),
        execution_cost=Decimal("5"),
        volume_30d=Decimal("100000"),
        projected_cycle_volume=Decimal("500000"),
    )
    # 100 - 10 - 5 + 50
    assert nb == Decimal("135")
