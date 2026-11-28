import json
import os

import pytest
from fastapi.testclient import TestClient

from cryptopilot.api import create_app
from cryptopilot.risk import OrderRequest
from cryptopilot.testnet import TestnetError, TestnetMirror

KEY, SEC = "A" * 64, "B" * 64


class FakeEx:
    def __init__(self, host="https://testnet.binance.vision/api/v3", fail=None):
        self.urls = {"api": {"public": host, "private": host}}
        self.markets = {}
        self.orders = []
        self.fail = fail
        self.balance = {"BTC": 1.0, "ETH": 0.0, "USDT": 10000.0}

    def load_markets(self):
        self.markets = {"BTC/USDT": {"limits": {"amount": {"min": 1e-5}, "cost": {"min": 5}}},
                        "ETH/USDT": {"limits": {"amount": {"min": 1e-4}, "cost": {"min": 5}}}}
        return self.markets

    def amount_to_precision(self, sym, q):
        return f"{int(q * 1e5) / 1e5:.5f}"

    def fetch_balance(self):
        return {"free": dict(self.balance), "total": dict(self.balance)}

    def fetch_ticker(self, sym):
        return {"last": 60000.0}

    def create_order(self, sym, typ, side, amount, price=None, params=None):
        if self.fail:
            raise self.fail
        self.orders.append((sym, side, amount, params))
        return {"id": len(self.orders), "average": 60010.0, "cost": amount * 60010.0,
                "fee": {"cost": 0.001 * amount, "currency": sym.split("/")[0]}}


def mirror_for(engine, ex):
    tm = TestnetMirror(engine.db, engine.s, factory=lambda: ex)
    tm.save_keys(KEY, SEC)
    engine.testnet = tm
    engine.broker.on_fill = tm.mirror
    return tm


def test_refuses_anything_but_testnet(engine):
    tm = mirror_for(engine, FakeEx(host="https://api.binance.com/api/v3"))
    st = tm.status(check=True)
    assert not st["connected"] and "no apunta al Testnet" in st["error"]


def test_mirror_buy_and_sell_with_symbol_mapping(engine):
    ex = FakeEx()
    tm = mirror_for(engine, ex)
    tm.set_enabled(True)
    p = engine.market.last_price("BTC/EUR")
    assert engine.submit(OrderRequest("t1", "BTC/EUR", "BUY", p, p * 0.98, p * 1.06)).approved
    assert engine.submit(OrderRequest("t2", "BTC/EUR", "SELL", p), reason="test").approved
    rows = engine.db.query("SELECT * FROM testnet_orders ORDER BY id")
    assert [r["side"] for r in rows] == ["BUY", "SELL"] and all(r["status"] == "OK" for r in rows)
    assert rows[0]["testnet_symbol"] == "BTC/USDT" and ex.orders[0][1] == "buy"
    assert rows[0]["paper_price"] == pytest.approx(p) and rows[0]["latency_ms"] is not None


def test_mirror_errors_never_break_simulation(engine):
    tm = mirror_for(engine, FakeEx(fail=RuntimeError("caída del testnet")))
    tm.set_enabled(True)
    p = engine.market.last_price("ETH/EUR")
    assert engine.submit(OrderRequest("e1", "ETH/EUR", "BUY", p, p * 0.98, p * 1.06)).approved
    assert engine.open_trades()  # la simulación sigue
    r = engine.db.one("SELECT * FROM testnet_orders")
    assert r["status"] == "ERROR" and "caída" in r["error"]
    assert engine.db.one("SELECT COUNT(*) n FROM audit WHERE level='critical'")["n"] == 0


def test_sell_limited_to_free_balance_and_disabled_does_nothing(engine):
    ex = FakeEx()
    tm = mirror_for(engine, ex)
    tm.mirror("SELL", "ETH/EUR", 0.5, 1, 3000)  # desactivado
    assert not ex.orders
    tm.set_enabled(True)
    tm.mirror("SELL", "ETH/EUR", 0.5, 1, 3000)  # sin ETH en testnet
    assert engine.db.one("SELECT error FROM testnet_orders")["error"].startswith("Sin saldo")


def test_test_order_uses_binance_test_endpoint(engine):
    ex = FakeEx()
    tm = mirror_for(engine, ex)
    r = tm.test_order()
    assert r["ok"] and ex.orders[-1][3] == {"test": True}


def test_keys_stored_locally_never_returned(settings):
    with TestClient(create_app(settings)) as c:
        tm = c.app.state.engine.testnet
        tm._factory = lambda: FakeEx()
        assert c.post("/api/testnet/keys", json={"api_key": "x", "secret": "y"}).status_code == 422
        r = c.post("/api/testnet/keys", json={"api_key": KEY, "secret": SEC}).json()
        assert r["ok"] is True and r["symbols"]["BTC/EUR"] == "BTC/USDT"
        body = json.dumps(c.get("/api/testnet?check=true").json()) + json.dumps(c.get("/api/state").json())
        assert KEY not in body and SEC not in body
        assert KEY not in json.dumps(c.get("/api/audit?limit=500").json())
        assert oct(os.stat(tm.secrets_path).st_mode)[-3:] == "600"
        assert c.post("/api/testnet/enable", json={"enabled": True}).json()["enabled"] is True
        assert c.delete("/api/testnet/keys").json()["ok"] and not tm.secrets_path.exists()
        assert c.get("/api/testnet").json()["enabled"] is False
