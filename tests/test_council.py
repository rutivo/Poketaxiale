import asyncio
import json

import numpy as np
import pytest

from cryptopilot import learning
from cryptopilot.backtest import run_backtest, run_backtest_council
from cryptopilot.config import Settings
from cryptopilot.council import entry_council, features, position_council, scenarios, signal_outcomes, strategy_stats
from cryptopilot.risk import Decision, OrderRequest
from cryptopilot.strategy import STRATEGIES
from cryptopilot.swarm import EventBus, Swarm
from tests.conftest import arrays

ST = STRATEGIES["trend_breakout"]


def test_scenarios_and_stats_do_not_look_ahead():
    s = Settings()
    c = arrays(n=2500)
    i = 1800
    f1 = features(c, s)
    c2 = {k: v.copy() for k, v in c.items()}
    for k in ("open", "high", "low", "close"):
        c2[k][i + 1:] *= 1.7  # futuro distinto
    f2 = features(c2, s)
    a, b = scenarios(f1, i), scenarios(f2, i)
    assert a["n"] == b["n"] and a["pA"] == pytest.approx(b["pA"]) and a["mean"] == pytest.approx(b["mean"])
    assert abs(a["pA"] + a["pB"] + a["pC"] - 1) < 1e-9
    o1 = signal_outcomes(c, ST, ST.defaults, s)
    o2 = signal_outcomes(c2, ST, ST.defaults, s)
    assert strategy_stats(o1, i) == strategy_stats(o2, i)


def test_auditor_veto_blocks_buy_and_reasons_recorded():
    s = Settings()
    c = arrays(n=2500)
    f, out = features(c, s), signal_outcomes(c, ST, ST.defaults, s)
    i = 2400
    p = c["close"][i]
    v = entry_council(f, out, i, p, p * 0.98, p * 1.1, Decision(False, "Botón de emergencia activo"), s)
    assert v["action"] == "NO COMPRAR" and v["votes"]["auditor"]["veto"]
    assert set(v["votes"]) == {"analista", "estratega", "ingeniero", "auditor", "coordinador"}
    assert "Noticias: sin fuente" in v["votes"]["analista"]["text"]  # no se inventan noticias


def test_council_never_lowers_stop_and_respects_rules():
    s = Settings()
    c = arrays(n=2500)
    f = features(c, s)
    i = 2400
    p = float(c["close"][i])
    win = dict(qty=0.001, entry_price=p * 0.9, stop=p * 0.88, entry_fee=0.01, risk_eur=0.5, partial=0)
    v = position_council(f, i, win, s, None, p * 0.5, rules=dict(raise_stop=True))
    assert v["new_stop"] is None or v["new_stop"] > win["stop"]
    lose = dict(qty=0.001, entry_price=p * 1.05, stop=p * 0.97, entry_fee=0.01, risk_eur=0.5, partial=0)
    v = position_council(f, i, lose, s, None, None)
    assert v["action"] == "MANTENER"  # no vende por una bajada sin señal de la estrategia
    v = position_council(f, i, lose, s, "Stop dinámico (chandelier)", None)
    assert v["action"] == "CERRAR"


def test_council_backtest_matches_validated_strategy():
    s = Settings()
    c = arrays()
    base = run_backtest(c, ST, ST.defaults, s, 1500)
    cons = run_backtest_council(c, ST, ST.defaults, s, 1500)
    assert cons["net_pnl"] == pytest.approx(base["net_pnl"], abs=0.5)
    assert "MANTENER" in cons["actions"]


def test_partial_sell_and_raise_stop_accounting(engine):
    p = engine.market.last_price("BTC/EUR")
    assert engine.submit(OrderRequest("pp1", "BTC/EUR", "BUY", p, p * 0.98, p * 1.06)).approved
    t = engine.open_trades()[0]
    cash0 = engine.db.kv_get("cash")
    d = engine.submit(OrderRequest("pp2", "BTC/EUR", "SELL", p * 1.02), reason="parcial", fraction=0.5)
    assert d.approved
    t2 = engine.open_trades()[0]
    assert t2["qty"] == pytest.approx(t["qty"] / 2) and t2["partial"] == 1
    part = engine.db.one("SELECT * FROM trades WHERE partial=1 AND status='CLOSED'")
    assert part["pnl"] > 0 and engine.db.kv_get("cash") > cash0
    assert not engine.broker.raise_stop(t2["id"], t2["stop"] * 0.9)  # bajar: imposible
    assert engine.broker.raise_stop(t2["id"], t2["stop"] * 1.01)
    assert not engine.submit(OrderRequest("pp3", "BTC/EUR", "BUY", p * 0.95, p * 0.93, p)).approved  # sin promediar


def test_live_council_records_votes_and_learns(engine, monkeypatch):
    monkeypatch.setattr(ST, "entry", lambda d, i, p: (d["c"][i] * 0.98, d["c"][i] * 1.08, "forzada en prueba"))

    async def go():
        sw = Swarm(engine, EventBus(engine.db))
        return await sw.run_cycle("test")
    res = asyncio.run(go())
    rows = engine.db.query("SELECT * FROM decisions")
    assert len(rows) == 2 and all(set(json.loads(r["votes"])) >= {"analista", "auditor", "coordinador"} for r in rows)
    bought = [r for r in rows if r["action"] == "COMPRAR"]
    assert res["executed"] == len(bought)
    for r in bought:
        assert engine.db.one("SELECT 1 FROM trades WHERE decision_id=?", (r["id"],))
    # Al cerrar la operación, el aprendizaje evalúa la decisión
    if bought:
        t = engine.open_trades()[0]
        engine.submit(OrderRequest("cl", t["symbol"], "SELL", t["entry_price"] * 1.1), reason="test")
        learning.evaluate(engine)
        ev = engine.db.one("SELECT * FROM decisions WHERE trade_id IS NULL AND action='COMPRAR' AND evaluated_ts IS NOT NULL")
        assert ev and ev["correct"] == 1
    sm = learning.summary(engine)
    assert sm["total"] == 2 and sm["benchmark_equity"] is not None
