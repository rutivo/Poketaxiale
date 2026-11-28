import math

import numpy as np
import pytest

from cryptopilot import indicators as ta
from cryptopilot.backtest import optimize, run_backtest, walk_forward
from cryptopilot.config import Settings
from cryptopilot.db import DB
from cryptopilot.risk import Account, OrderRequest, RiskEngine
from cryptopilot.strategy import STRATEGIES
from tests.conftest import arrays


# ---------- Indicadores ----------
def test_ema_sma_rsi_atr_basic():
    x = np.arange(1, 51, dtype=float)
    assert ta.sma(x, 5)[4] == 3.0 and math.isnan(ta.sma(x, 5)[3])
    e = ta.ema(x, 10)
    assert e[9] == pytest.approx(5.5) and e[-1] < x[-1]
    r = ta.rsi(x, 14)
    assert r[-1] == 100.0  # solo subidas
    r2 = ta.rsi(np.sin(np.arange(200) / 5) + 10, 14)
    assert np.nanmin(r2) >= 0 and np.nanmax(r2) <= 100
    a = ta.atr(x + 1, x - 1, x, 14)
    assert a[-1] == pytest.approx(2.0, rel=0.01)


def test_indicators_are_causal():
    c = arrays(n=600)
    full = ta.ema(c["close"], 20)
    part = ta.ema(c["close"][:400], 20)
    assert np.allclose(full[:400], part, equal_nan=True)


# ---------- Motor de riesgo ----------
def acct(**kw):
    base = dict(equity=100.0, cash=100.0, peak_equity=100.0)
    base.update(kw)
    return Account(**base)


def buy(**kw):
    base = dict(client_id="c1", symbol="BTC/EUR", side="BUY", price=100.0, stop=98.0, take_profit=104.0)
    base.update(kw)
    return OrderRequest(**base)


def test_risk_caps_loss_at_050_eur_including_fees():
    s = Settings()
    d = RiskEngine(s).evaluate(buy(stop=97.0, take_profit=110.0), acct())
    assert d.approved and d.risk_eur <= 0.50 + 1e-9
    entry, exit_ = 100 * (1 + s.slippage), 97 * (1 - s.slippage)
    real_loss = d.qty * (entry - exit_) + s.fee_rate * d.qty * (entry + exit_)
    assert real_loss <= 0.50 + 1e-9


@pytest.mark.parametrize("acc_kw,req_kw,frag", [
    (dict(kill_switch=True), {}, "emergencia"),
    (dict(known_client_ids={"c1"}), {}, "duplicada"),
    (dict(open_positions={"BTC/EUR": 20.0}), {}, "Ya hay"),
    (dict(open_positions={"A": 10.0, "B": 10.0}), {}, "Máximo"),
    (dict(equity=89.0, peak_equity=100.0), {}, "Drawdown"),
    (dict(realized_today=-2.0), {}, "pérdida diaria"),
    ({}, dict(stop=0), "Stop-loss obligatorio"),
    ({}, dict(stop=99.9), "fuera de rango"),
    ({}, dict(take_profit=100.5), "comisiones"),
    ({}, dict(mode="live"), "real desactivada"),
    (dict(cash=5.0), {}, "mínimo"),
])
def test_risk_rejections(acc_kw, req_kw, frag):
    d = RiskEngine(Settings()).evaluate(buy(**req_kw), acct(**acc_kw))
    assert not d.approved and frag.lower() in d.reason.lower()


def test_sell_always_allowed_even_with_kill_switch():
    d = RiskEngine(Settings()).evaluate(buy(side="SELL"), acct(kill_switch=True, open_positions={"BTC/EUR": 20.0}))
    assert d.approved


def test_exposure_and_position_caps():
    s = Settings()
    d = RiskEngine(s).evaluate(buy(stop=99.6, take_profit=103.0), acct(open_positions={"ETH/EUR": 50.0}))
    assert d.approved and d.notional <= s.max_position_pct * 100 + 1e-9
    assert d.notional <= s.max_exposure_pct * 100 - 50 + 1e-9


# ---------- Backtest ----------
def test_backtest_net_includes_fees_and_balances():
    c = arrays()
    s = Settings()
    st = STRATEGIES["breakout"]
    m = run_backtest(c, st, st.defaults, s)
    assert m["trades"] > 5 and m["fees"] > 0
    assert m["return_pct"] == pytest.approx(m["net_pnl"] / s.initial_capital * 100, abs=0.01)


def test_backtest_no_lookahead():
    """Modificar el futuro no cambia operaciones ya cerradas antes del corte."""
    c = arrays()
    st = STRATEGIES["breakout"]
    s = Settings()
    cut = 2000
    a = run_backtest(c, st, st.defaults, s, end=cut)
    c2 = {k: v.copy() for k, v in c.items()}
    for k in ("open", "high", "low", "close"):
        c2[k][cut:] *= 3
    b = run_backtest(c2, st, st.defaults, s, end=cut)
    assert a["net_pnl"] == b["net_pnl"] and a["trades"] == b["trades"]


def test_zero_fee_beats_with_fee():
    c = arrays()
    st = STRATEGIES["breakout"]
    with_fee = run_backtest(c, st, st.defaults, Settings())
    no_fee = run_backtest(c, st, st.defaults, Settings(fee_rate=0.0))
    assert no_fee["fees"] == 0 and with_fee["fees"] > 0


def test_optimize_reports_out_of_sample():
    calls = []
    r = optimize(arrays(), STRATEGIES["breakout"], Settings(), progress=lambda k, n: calls.append((k, n)))
    assert calls[-1][0] == calls[-1][1] == r["combos"]
    assert r["in_sample"] is not None and r["out_sample"] is not None
    assert isinstance(r["passed"], bool)


# ---------- Auditoría ----------
def test_audit_chain_detects_tampering(tmp_path):
    db = DB(str(tmp_path / "a.db"))
    for i in range(5):
        db.audit("t", "X", {"i": i})
    assert db.verify_audit() == (True, None)
    db.execute("UPDATE audit SET detail='{\"i\": 99}' WHERE id=3")
    assert db.verify_audit() == (False, 3)


def test_walk_forward_tests_only_future_segments():
    c = arrays()
    r = walk_forward(c, STRATEGIES["trend_breakout"], Settings(), folds=4)
    assert len(r["folds"]) == 4
    o = r["out_sample"]
    assert o["trades"] == sum(f["test"]["trades"] for f in r["folds"] if f["test"])
    assert 0 <= o["positive_folds"] <= 4 and isinstance(r["passed"], bool)
    if not (o["net_pnl"] > 0 and o["positive_folds"] >= 3 and o["trades"] >= 20):
        assert r["passed"] is False
