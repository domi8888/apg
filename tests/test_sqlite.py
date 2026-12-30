from datetime import datetime, timezone
from decimal import Decimal

from apg.core.config import APGConfig
from apg.core.lots import LotLedger
from apg.core.types import Fill, OrderKind, Side
from apg.store.sqlite import SQLiteStore

T0 = datetime(2025, 1, 1, tzinfo=timezone.utc)


def test_schema_includes_cash_adjustments(workdir):
    store = SQLiteStore(workdir / "apg.db")
    names = store.table_names()
    assert "cash_adjustments" in names
    assert "lots" in names and "fills" in names and "orders" in names
    store.close()


def test_config_roundtrip(workdir):
    with SQLiteStore(workdir / "apg.db") as store:
        cfg = APGConfig().model_dump(mode="json")
        store.save_config("apg-v1", cfg, T0)
        loaded = store.load_config("apg-v1")
        assert loaded["initial_equity"] == "10000"
        assert store.load_config("missing") is None


def test_orders_fills_lots_roundtrip(workdir):
    with SQLiteStore(workdir / "apg.db") as store:
        store.upsert_order(
            {
                "client_order_id": "E1",
                "strategy_id": "apg-v1",
                "symbol": "BTCUSDC-PERP.BINANCE",
                "side": "BUY",
                "kind": "ENTRY",
                "order_type": "LIMIT_MAKER",
                "price": "49900",
                "quantity": "0.005",
                "filled_quantity": "0",
                "status": "OPEN",
                "created_at": T0,
                "updated_at": T0,
            }
        )
        store.commit()
        assert len(store.load_orders()) == 1
        assert len(store.load_orders(statuses=["OPEN"])) == 1

        store.insert_fill(T0, "BUY", Decimal("49900"), Decimal("0.005"), client_order_id="E1", kind="ENTRY", level=1)
        store.insert_fill(T0, "SELL", Decimal("50200"), Decimal("0.005"), client_order_id="X1", kind="EXIT", lot_id="L000001")
        store.commit()
        assert store.fill_count() == 2

        ledger = LotLedger(Decimal("0.1"))
        lot = ledger.add_entry_fill(
            Fill(
                ts=T0,
                client_order_id="E1",
                side=Side.BUY,
                price=Decimal("49900"),
                qty=Decimal("0.005"),
                kind=OrderKind.ENTRY,
                level=1,
                entry_spacing=Decimal("100"),
                order_id="E1",
            ),
            Decimal("0.006"),
        )
        store.upsert_lot(lot)
        store.commit()
        rows = store.load_lots()
        assert len(rows) == 1
        assert rows[0]["entry_price"] == Decimal("49900")
        assert rows[0]["entry_time"] == T0
        assert rows[0]["tp_state"] == "UNQUALIFIED"


def test_snapshots_events_fillrate_vip(workdir):
    with SQLiteStore(workdir / "apg.db") as store:
        store.save_core_position(Decimal("0.005"), Decimal("49900"), T0)
        store.insert_account_snapshot(
            T0, Decimal("10000"), Decimal("9000"), Decimal("0.005"), Decimal("49900"), Decimal("50000")
        )
        store.insert_event(T0, "lot_opened", {"lot_id": "L000001"})
        store.insert_fill_rate_state(T0, 4.0, 3.5, 0.5, 0.5, 2.0, 1.0, 0.9, 80, 72, 7, "tighten")
        store.insert_vip_volume(T0, Decimal("500"), Decimal("0"), "VIP0", Decimal("500"))
        store.commit()
        for table in ("core_position", "account_snapshots", "strategy_events", "fill_rate_state", "vip_volume"):
            count = store.conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
            assert count == 1, table


def test_upgrade_preserves_previous_state_and_creates_costs_once(workdir):
    path = workdir / "upgrade.db"
    with SQLiteStore(path) as store:
        store.set_kv("anchor_price", "49900.1")
        store.conn.execute("DROP TABLE cash_adjustments")
        store.commit()
    for _ in range(2):
        with SQLiteStore(path) as store:
            assert store.get_kv("anchor_price") == "49900.1"
            assert "cash_adjustments" in store.table_names()
            store.add_cost("fee:existing", T0, "USDC", Decimal("0.01"), Decimal("0.01"))
            store.commit()
            assert store.total_costs() == Decimal("0.01")
