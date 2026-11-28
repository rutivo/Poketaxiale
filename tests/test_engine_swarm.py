import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from cryptopilot import phases
from cryptopilot.api import create_app
from cryptopilot.config import Settings
from cryptopilot.llm import BudgetExceeded, LLMClient
from cryptopilot.risk import OrderRequest
from cryptopilot.swarm import ACTIVE, EventBus, Swarm


def test_engine_buy_sell_accounting_and_duplicates(engine):
    p = engine.market.last_price("BTC/EUR")
    req = OrderRequest("k1", "BTC/EUR", "BUY", p, p * 0.98, p * 1.05)
    d = engine.submit(req, "test")
    assert d.approved
    cash_after = engine.db.kv_get("cash")
    assert cash_after < 100
    assert not engine.submit(req, "test").approved  # mismo id -> duplicada
    assert not engine.submit(OrderRequest("k2", "BTC/EUR", "BUY", p, p * 0.98, p * 1.05)).approved
    assert engine.submit(OrderRequest("k3", "BTC/EUR", "SELL", p), reason="test").approved
    t = engine.db.one("SELECT * FROM trades WHERE client_id='k1'")
    assert t["status"] == "CLOSED" and t["pnl"] < 0  # mismo precio: pierde comisiones+deslizamiento
    assert engine.db.kv_get("cash") == pytest.approx(100 + t["pnl"])


def test_emergency_closes_and_blocks(engine):
    p = engine.market.last_price("ETH/EUR")
    assert engine.submit(OrderRequest("e1", "ETH/EUR", "BUY", p, p * 0.98, p * 1.05)).approved
    closed = engine.emergency("prueba")
    assert len(closed) == 1 and not engine.open_trades()
    assert not engine.submit(OrderRequest("e2", "ETH/EUR", "BUY", p, p * 0.98, p * 1.05)).approved
    engine.reset_emergency()
    assert engine.submit(OrderRequest("e3", "ETH/EUR", "BUY", p, p * 0.98, p * 1.05)).approved


def test_protect_hits_stop_on_later_candle(engine):
    sym = "BTC/EUR"
    last = engine.db.one("SELECT * FROM candles WHERE symbol=? ORDER BY ts DESC LIMIT 1", (sym,))
    p = last["close"]
    req = OrderRequest("s1", sym, "BUY", p, p * 0.99, p * 1.05, ts=last["ts"])
    engine.submit(req)
    engine.db.execute("UPDATE trades SET entry_ts=? WHERE client_id='s1'", (last["ts"] + 3600,))
    engine.db.execute("INSERT INTO candles VALUES(?,?,?,?,?,?,?,?)",
                      (sym, "1h", last["ts"] + 3600, p, p * 1.001, p * 0.97, p * 0.975, 1.0))
    closed = engine.protect()
    assert closed and closed[0]["reason"] == "stop-loss"
    t = engine.db.one("SELECT * FROM trades WHERE client_id='s1'")
    assert t["risk_eur"] <= 0.5 and -t["pnl"] <= 0.5 + 1e-6


def test_live_mode_impossible(settings):
    from cryptopilot.engine import Engine
    from cryptopilot.db import DB
    e = Engine(settings, DB(":memory:"))
    e.market.update("BTC/EUR")
    p = e.market.last_price("BTC/EUR")
    d = e.submit(OrderRequest("l1", "BTC/EUR", "BUY", p, p * 0.98, p * 1.05, mode="live"))
    assert not d.approved and "real" in d.reason


def test_phase_never_reaches_live(engine):
    with pytest.raises(PermissionError):
        phases.advance(engine.db, engine.s, "si")
    for _ in range(4):
        phases.advance(engine.db, engine.s, "AVANZAR")
    assert engine.db.kv_get("phase") == 5
    with pytest.raises(PermissionError):
        phases.advance(engine.db, engine.s, "AVANZAR")
    crit = {c["key"]: c["ok"] for c in phases.criteria(engine.db, engine.s)}
    assert crit["weeks"] is False and crit["trades"] is False


# ---------- Enjambre ----------
def run(coro):
    return asyncio.run(coro)


def test_swarm_cycle_real_states_and_concurrency_limit(engine):
    async def go():
        bus = EventBus(engine.db)
        sw = Swarm(engine, bus)
        q = bus.subscribe()
        max_active = 0
        orig = sw.set_state

        def spy(*a, **k):
            nonlocal max_active
            orig(*a, **k)
            max_active = max(max_active, sw.active_count())
        sw.set_state = spy
        res1, res2 = await asyncio.gather(sw.run_cycle("test"), sw.run_backtest("BTC/EUR", "breakout"))
        again = await sw.run_cycle("test")  # sin velas nuevas -> no repite análisis
        evs = []
        while not q.empty():
            evs.append(q.get_nowait())
        return res1, res2, again, evs, max_active, sw
    res1, res2, again, evs, max_active, sw = run(go())
    assert "signals" in res1 and again["skipped"] == "sin velas nuevas"
    assert max_active <= engine.s.max_concurrent_agents
    kinds = {e["kind"] for e in evs}
    assert {"state", "message", "cycle"} <= kinds
    assert all(e.get("tokens_in", 0) == 0 for e in evs)  # sin IA externa: 0 tokens
    for aid in ("coordinador", "analista", "estratega", "ingeniero"):
        assert sw.agents[aid]["tasks_done"] >= 1
    assert all(a["state"] not in ACTIVE for a in sw.agents.values())
    assert engine.db.one("SELECT COUNT(*) n FROM backtests")["n"] == 1


def test_swarm_paused_does_nothing(engine):
    async def go():
        sw = Swarm(engine, EventBus(engine.db))
        sw.pause()
        return await sw.run_cycle()
    assert "pausado" in run(go())["skipped"]


# ---------- IA externa con tope ----------
class FakeResp:
    def __init__(self):
        self.usage = type("U", (), {"input_tokens": 1000, "output_tokens": 200})()
        self.stop_reason = "end_turn"
        self.content = [type("B", (), {"type": "text", "text": "Resumen"})()]


class FakeClient:
    def __init__(self):
        self.calls = 0
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        assert kw["model"] == "claude-haiku-5-5"
        return FakeResp()


def test_llm_disabled_by_default_and_budget_guard(engine):
    off = LLMClient(engine.db, engine.s, FakeClient())
    with pytest.raises(BudgetExceeded):
        off.ask("coordinador", "s", "p")
    s = Settings(db_path=engine.s.db_path, llm_enabled=True, llm_budget_eur=0.0002)
    fc = FakeClient()
    on = LLMClient(engine.db, s, fc)
    r = on.ask("coordinador", "s", "p", max_tokens=100)
    assert r["text"] == "Resumen" and r["cost_eur"] > 0 and fc.calls == 1
    with pytest.raises(BudgetExceeded):
        on.ask("coordinador", "s", "p", max_tokens=100)
    assert fc.calls == 1  # bloqueado antes de llamar


def test_budget_validation():
    with pytest.raises(ValueError):
        Settings(infra_cost_eur=14, llm_budget_eur=2).validate()


# ---------- API ----------
def test_api_smoke(settings):
    settings.api_token = "secreto"
    with TestClient(create_app(settings)) as c:
        assert c.get("/api/state").status_code == 401
        h = {"X-Token": "secreto"}
        c.app.state.engine.market.update("BTC/EUR")
        st = c.get("/api/state", headers=h).json()
        assert st["mode"] == "SIMULACIÓN" and st["live_trading"] is False and len(st["swarm"]["agents"]) == 5
        assert st["costs"]["budget"] == 15.0
        assert c.get("/api/candles?symbol=BTC/EUR", headers=h).json()["candles"]
        assert c.post("/api/phase/advance", json={"confirm": "no"}, headers=h).status_code == 403
        assert c.post("/api/emergency", headers=h).json()["ok"]
        assert c.get("/api/state", headers=h).json()["kill_switch"] is True
        assert c.post("/api/emergency/reset", json={"confirm": "x"}, headers=h).status_code == 400
        assert c.post("/api/emergency/reset", json={"confirm": "REARMAR"}, headers=h).json()["ok"]
        assert c.get("/api/audit", headers=h).json()["chain_ok"] is True
        assert c.post("/api/ask", json={"question": "hola"}, headers=h).json()["used_llm"] is False
        assert c.get("/", headers=h).status_code == 200


def test_same_agent_never_runs_two_tasks_at_once(engine):
    async def go():
        sw = Swarm(engine, EventBus(engine.db))
        running, peak = 0, 0
        orig = sw.e.market.candles

        def slow(*a, **k):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            time.sleep(0.05)
            running -= 1
            return orig(*a, **k)
        sw.e.market.candles = slow
        await asyncio.gather(sw.run_backtest("BTC/EUR", "breakout"), sw.run_backtest("ETH/EUR", "breakout"))
        return peak
    assert run(go()) == 1


def test_cycle_executes_approved_signal_end_to_end(engine, monkeypatch):
    from cryptopilot.strategy import STRATEGIES
    st = STRATEGIES["trend_breakout"]
    monkeypatch.setattr(st, "entry", lambda d, i, p: (d["c"][i] * 0.98, d["c"][i] * 1.06, "forzada en prueba"))

    async def go():
        sw = Swarm(engine, EventBus(engine.db))
        return await sw.run_cycle("test")
    res = run(go())
    assert res["executed"] == 2  # BTC y ETH
    sig = engine.db.query("SELECT decision FROM signals")
    assert [s["decision"] for s in sig] == ["aprobada", "aprobada"]
    opens = engine.open_trades()
    assert len(opens) == 2 and all(t["risk_eur"] <= 0.5 + 1e-9 for t in opens)
    ok, _ = engine.db.verify_audit()
    assert ok


def test_reconfigure_risk_and_capital_archives_not_deletes(engine):
    p = engine.market.last_price("BTC/EUR")
    assert engine.submit(OrderRequest("r1", "BTC/EUR", "BUY", p, p * 0.98, p * 1.05)).approved
    with pytest.raises(ValueError):
        engine.reconfigure(100, "agresivo")  # no existe
    r = engine.reconfigure(100, "equilibrado")  # solo perfil: no reinicia
    assert not r["restarted"] and engine.s.daily_loss_limit_eur == 4.0 and engine.open_trades()
    r = engine.reconfigure(1000, "equilibrado")
    assert r["restarted"] and not engine.open_trades()
    assert engine.db.kv_get("cash") == 1000
    assert engine.db.one("SELECT COUNT(*) n FROM trades WHERE mode='archivo'")["n"] == 1  # archivado, no borrado
    assert engine.snapshot()["closed_trades"] == 0
    d = engine.risk.evaluate(OrderRequest("r2", "BTC/EUR", "BUY", p, p * 0.98, p * 1.05), engine.account("r2"))
    assert d.approved and 9.9 < d.risk_eur <= 10.0 + 1e-9  # 1 % de 1.000 €
    assert d.notional <= 500 + 1e-9  # máx. 50 % por posición, sin apalancamiento
    from cryptopilot.engine import Engine
    again = Engine(Settings(db_path=engine.s.db_path, data_source="synthetic", autostart=False), engine.db)
    assert again.s.initial_capital == 1000 and again.s.profile == "equilibrado"  # persiste


def test_api_settings_requires_confirmation(settings):
    with TestClient(create_app(settings)) as c:
        assert c.post("/api/settings", json={"capital": 500, "profile": "equilibrado"}).status_code == 400
        assert c.post("/api/settings", json={"capital": 500, "profile": "equilibrado", "confirm": "REINICIAR"}).json()["restarted"]
        assert c.get("/api/state").json()["settings"]["capital"] == 500
