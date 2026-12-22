"""Unit tests for SQLite WAL readonly mode and atomic StatePublisher/StateReader."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from apg.core.lots import LotLedger
from apg.core.types import Fill, OrderKind, Side
from apg.store.sqlite import SQLiteStore
from nautilus.state import StatePublisher, StateReader


def test_sqlite_wal_and_readonly_concurrent_access(tmp_path):
    db_path = tmp_path / "apg.db"
    ledger = LotLedger(Decimal("0.1"))
    lot = ledger.add_entry_fill(
        Fill(
            ts=datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc),
            client_order_id="E1",
            side=Side.BUY,
            price=Decimal("44500"),
            qty=Decimal("0.005"),
            kind=OrderKind.ENTRY,
            level=3,
            entry_spacing=Decimal("100"),
            order_id="E1",
        ),
        Decimal("0.06"),
        is_runner=True,
    )
    with SQLiteStore(db_path) as writer:
        mode = writer.conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"
        writer.upsert_lot(lot)
        writer.commit()

        # Concurrent read-only reader sees the committed Runner lot cleanly
        with SQLiteStore(db_path, readonly=True) as reader:
            rows = reader.load_lots()
            assert len(rows) == 1
            assert rows[0]["lot_id"] == lot.lot_id
            assert rows[0]["is_runner"] is True


def test_state_publisher_and_reader(tmp_path):
    pub = StatePublisher(tmp_path)
    pub.write_snapshot(
        {
            "strategy_id": "apg-test",
            "env": "testnet",
            "status": "RUNNING",
            "warmup_ready": True,
            "reconcile_ok": True,
            "account": {"initial_equity": "6000", "equity": "6012.5"},
        }
    )
    pub.append_action("runner_lot_opened", {"lot_id": "L000001", "target": "47170.0"})

    reader = StateReader(tmp_path)
    snap = reader.read_snapshot()
    assert snap is not None and snap["status"] == "RUNNING"
    actions = reader.read_actions(limit=10)
    assert len(actions) == 1 and actions[0]["type"] == "runner_lot_opened"

    # Fail-closed control reader
    assert pub.read_control()["pause_buy"] is False
    ctrl = reader.update_control(pause_buy=True, reason="test")
    assert ctrl["pause_buy"] is True
    assert pub.read_control()["pause_buy"] is True
    pub.control_path.write_text("{corrupt json", encoding="utf-8")
    assert pub.read_control_strict() is None
