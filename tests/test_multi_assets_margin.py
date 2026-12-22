"""Multi-Assets Mode（cross）账户级保证金读取测试。"""

from __future__ import annotations

import json
import tempfile
from decimal import Decimal
from pathlib import Path

import pytest

from nautilus import strategy as strategy_mod
from nautilus.binance_rest import fetch_account_margin


class _FakeResponse:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_account_margin_parses_v3_fields(monkeypatch):
    captured = {}

    def fake_poster(req, timeout=10):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        return _FakeResponse(
            {
                "totalMarginBalance": "3712.94778676",
                "availableBalance": "3712.94778676",
                "assets": [{"asset": "USDC", "walletBalance": "-437.02877204"}],
            }
        )

    monkeypatch.setenv("BINANCE_API_KEY", "k")
    monkeypatch.setenv("BINANCE_API_SECRET", "s")
    data = fetch_account_margin(env_name="live", poster=fake_poster)
    assert data == {
        "available_balance": Decimal("3712.94778676"),
        "total_margin_balance": Decimal("3712.94778676"),
    }
    assert "/fapi/v3/account?" in captured["url"]
    assert "signature=" in captured["url"]
    assert captured["headers"].get("X-mbx-apikey") == "k" or captured["headers"].get("X-MBX-APIKEY") == "k"


def test_fetch_account_margin_returns_none_without_creds(monkeypatch):
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)
    assert fetch_account_margin(env_name="live") is None


def test_fetch_account_margin_returns_none_on_errors(monkeypatch):
    def failing_poster(req, timeout=10):
        raise OSError("network down")

    monkeypatch.setenv("BINANCE_API_KEY", "k")
    monkeypatch.setenv("BINANCE_API_SECRET", "s")
    assert fetch_account_margin(env_name="live", poster=failing_poster) is None


def _make_strategy(tmp_path: Path, *, margin_mode: str):
    nautilus_trader = pytest.importorskip("nautilus_trader")
    assert nautilus_trader is not None
    from nautilus.strategy import APGNautilusConfig, APGNautilusStrategy

    src = Path(__file__).resolve().parent / "fixtures" / "test_config.json"
    raw = src.read_text(encoding="utf-8").replace('"margin_mode": "isolated"', f'"margin_mode": "{margin_mode}"')
    cfg = tmp_path / f"cfg_{margin_mode}.json"
    cfg.write_text(raw, encoding="utf-8")
    return APGNautilusStrategy(
        config=APGNautilusConfig(
            config_path=str(cfg),
            data_dir=str(tmp_path / f"rt_{margin_mode}"),
            env_name="live",
            warmup_days=1,
            heartbeat_secs=60,
            dry_run=True,
        )
    )


def test_cross_mode_uses_rest_account_margin_and_caches(monkeypatch):
    calls = []

    def fake_fetch(*, env_name, timeout_sec=5.0):
        calls.append(env_name)
        return {
            "available_balance": Decimal("3712.94778676"),
            "total_margin_balance": Decimal("3712.94778676"),
        }

    monkeypatch.setattr(strategy_mod, "fetch_account_margin", fake_fetch)
    with tempfile.TemporaryDirectory() as tmp:
        strat = _make_strategy(Path(tmp), margin_mode="cross")
        strat._refresh_exchange_margin_once()
        total, avail = strat._exchange_account_balances()
        assert total == Decimal("3712.94778676")
        assert avail == Decimal("3712.94778676")
        # _exchange_account_balances 只读缓存，不重复打 REST
        strat._exchange_account_balances()
        assert calls == ["live"]


def test_isolated_mode_does_not_call_rest(monkeypatch):
    monkeypatch.setattr(
        strategy_mod,
        "fetch_account_margin",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("isolated mode must not call REST")),
    )
    with tempfile.TemporaryDirectory() as tmp:
        strat = _make_strategy(Path(tmp), margin_mode="isolated")
        total, avail = strat._exchange_account_balances()
        assert total is None and avail is None


def test_step_cycle_is_not_reentrant(monkeypatch):
    from datetime import datetime, timezone

    with tempfile.TemporaryDirectory() as tmp:
        strat = _make_strategy(Path(tmp), margin_mode="cross")
        calls = []

        def inner(now):
            calls.append(now)
            if len(calls) == 1:
                strat._step_cycle(now)

        monkeypatch.setattr(strat, "_step_cycle_inner", inner)
        now = datetime(2026, 12, 22, tzinfo=timezone.utc)
        strat._step_cycle(now)
        assert len(calls) == 2


def test_pending_submit_slots_released_on_event():
    with tempfile.TemporaryDirectory() as tmp:
        strat = _make_strategy(Path(tmp), margin_mode="cross")
        strat._pending_submit_slots["O-1"] = "E:2"
        assert strat._pending_submit_slots == {"O-1": "E:2"}
        strat._release_pending_submit("O-1")
        assert strat._pending_submit_slots == {}
