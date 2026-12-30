from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from apg.core.lots import LotLedger
from apg.core.types import Fill, LotStatus, OrderKind, Side, TPState

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def _entry(order_id="o1", price="100", qty="0.5", fee="0", ts=T0, spacing="1"):
    return Fill(
        ts=ts,
        client_order_id=order_id,
        side=Side.BUY,
        price=Decimal(price),
        qty=Decimal(qty),
        fee=Decimal(fee),
        kind=OrderKind.ENTRY,
        level=1,
        entry_spacing=Decimal(spacing),
        order_id=order_id,
    )


def test_add_entry_fill_creates_lot_and_target():
    ledger = LotLedger(Decimal("0.1"))
    lot = ledger.add_entry_fill(_entry(fee="0.1"), Decimal("0.01"))
    assert lot.lot_id == "L000001"
    assert lot.entry_price == Decimal("100")
    assert lot.original_qty == Decimal("0.5")
    # target = 100 + (0.1 + 100*0.5*0.01)/0.5 = 100 + 1.2 = 101.2 -> ceil to tick 101.2
    assert lot.target_price == Decimal("101.2")
    assert lot.tp_state is TPState.UNQUALIFIED
    assert ledger.open_lots_qty == Decimal("0.5")


def test_target_price_rounds_up_to_tick():
    ledger = LotLedger(Decimal("0.1"))
    lot = ledger.add_entry_fill(_entry(price="100.03", qty="1", spacing="1"), Decimal("0.01"))
    # 100.03 * 1.01 = 101.0303 -> 101.1
    assert lot.target_price == Decimal("101.1")


def test_partial_fills_same_order_merge_weighted_price():
    ledger = LotLedger(Decimal("0.1"))
    ledger.add_entry_fill(_entry(price="100", qty="1", fee="0.1", ts=T0), Decimal("0.01"))
    lot = ledger.add_entry_fill(
        _entry(price="102", qty="1", fee="0.1", ts=T0 + timedelta(minutes=1)), Decimal("0.01")
    )
    assert lot.entry_price == Decimal("101")
    assert lot.original_qty == Decimal("2")
    assert lot.remaining_qty == Decimal("2")
    assert lot.entry_fee == Decimal("0.2")
    assert len(ledger.lots) == 1
    assert len(ledger.fills) == 2


def test_partial_exit_prorates_fee_and_recomputes_target():
    ledger = LotLedger(Decimal("0.1"))
    lot = ledger.add_entry_fill(_entry(price="100", qty="2", fee="0.4", spacing="2"), Decimal("0.02"))
    assert lot.target_price == Decimal("102.2")
    ledger.apply_exit_fill(lot.lot_id, Decimal("1"), Decimal("103"), Decimal("0"), T0 + timedelta(hours=1))
    # realized = 1*103 - 1*100 - 0.2 = 2.8
    assert lot.realized_pnl == Decimal("2.8")
    assert lot.status is LotStatus.PARTIAL
    assert lot.remaining_qty == Decimal("1")
    assert lot.entry_fee == Decimal("0.2")
    # remaining target = 100 + (0.2 + 100*1*0.02)/1 = 102.2
    assert lot.target_price == Decimal("102.2")
    assert lot.exit_qty == Decimal("1")

    ledger.apply_exit_fill(lot.lot_id, Decimal("1"), Decimal("102.5"), Decimal("0.05"), T0 + timedelta(hours=2))
    assert lot.status is LotStatus.CLOSED
    assert lot.remaining_qty == Decimal("0")
    assert lot.tp_state is TPState.CLOSED
    # 2.8 + (102.5 - 100 - 0.2 - 0.05) = 2.8 + 2.25 = 5.05
    assert lot.realized_pnl == Decimal("5.05")
    assert ledger.open_lots() == []


def test_exit_exceeding_remaining_raises():
    ledger = LotLedger(Decimal("0.1"))
    lot = ledger.add_entry_fill(_entry(qty="0.5"), Decimal("0.01"))
    with pytest.raises(ValueError):
        ledger.apply_exit_fill(lot.lot_id, Decimal("0.6"), Decimal("101"), Decimal("0"), T0)


def test_equity_and_reconciliation():
    ledger = LotLedger(Decimal("0.1"))
    lot = ledger.add_entry_fill(_entry(price="100", qty="1"), Decimal("0.01"))
    assert ledger.unrealized_pnl(Decimal("110")) == Decimal("10")
    assert ledger.equity(Decimal("1000"), Decimal("110")) == Decimal("1010")
    assert ledger.is_reconciled(Decimal("1"))
    assert not ledger.is_reconciled(Decimal("0.5"))
    assert ledger.reconcile_diff(Decimal("0.5")) == Decimal("0.5")

    ledger.apply_exit_fill(lot.lot_id, Decimal("1"), Decimal("110"), Decimal("0"), T0)
    assert ledger.realized_pnl == Decimal("10")
    assert ledger.equity(Decimal("1000"), Decimal("1")) == Decimal("1010")


def test_snapshot_and_restore_roundtrip():
    ledger = LotLedger(Decimal("0.1"))
    ledger.add_entry_fill(_entry(order_id="o1", qty="1"), Decimal("0.01"))
    ledger.add_entry_fill(_entry(order_id="o2", qty="1", price="99"), Decimal("0.01"))
    rows = ledger.snapshot_rows()
    restored = LotLedger(Decimal("0.1"))
    restored.restore_lots(rows)
    assert restored.open_lots_qty == Decimal("2")
    assert restored.lots["L000001"].entry_price == Decimal("100")
    # next lot id continues after restore
    lot = restored.add_entry_fill(_entry(order_id="o3", qty="1"), Decimal("0.01"))
    assert lot.lot_id == "L000003"


def test_closed_lot_remains_closed_on_late_entry_before_and_after_restart():
    for restart in (False, True):
        ledger = LotLedger(Decimal("0.1"))
        entry = _entry()
        first = ledger.add_entry_fill(entry, Decimal("0.01"))
        ledger.apply_exit_fill(first.lot_id, first.remaining_qty, first.target_price, Decimal("0"), T0)
        realized = ledger.realized_pnl
        if restart:
            ledger.restore_lots(ledger.snapshot_rows())
        second = ledger.add_entry_fill(entry, Decimal("0.01"))
        assert second.lot_id != first.lot_id
        assert ledger.lots[first.lot_id].status == LotStatus.CLOSED
        assert ledger.open_lots() == [second]
        assert ledger.open_lots_qty == entry.qty
        assert ledger.realized_pnl == realized
