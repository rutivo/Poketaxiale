"""Backtesting con comisiones y deslizamiento, sin mirar al futuro, y optimización con validación fuera de muestra.

Reglas de ejecución (conservadoras):
  - La señal se calcula con la vela CERRADA i y se ejecuta en la APERTURA de i+1.
  - Stop y objetivo se comprueban con máximo/mínimo de cada vela; si ambos se tocan, se asume el stop.
  - Si la vela abre por debajo del stop (hueco), se sale al precio de apertura.
"""
from __future__ import annotations

import math
from typing import Callable

import numpy as np

from .broker import buy_fill, sell_fill
from .config import TF_SECONDS, Settings
from .risk import Account, OrderRequest, RiskEngine
from .strategy import Strategy


def run_backtest(c: dict, strategy: Strategy, params: dict, s: Settings, start: int = 0, end: int | None = None,
                 symbol: str = "X", ind: dict | None = None) -> dict:
    n = len(c["close"])
    end = n if end is None else min(end, n)
    ind = ind if ind is not None else strategy.prepare(c, params)
    risk = RiskEngine(s)
    o, h, l, cl, ts = c["open"], c["high"], c["low"], c["close"], c["ts"]
    cash, peak = s.initial_capital, s.initial_capital
    pos, pending = None, None
    trades, curve = [], []
    day_pnl: dict[int, float] = {}
    last_entry: dict[str, int] = {}

    def close(i, price, reason):
        nonlocal cash, pos
        fill = sell_fill(price, s)
        gross = fill * pos["qty"]
        fee = gross * s.fee_rate
        pnl = gross - fee - pos["cost"]
        cash += gross - fee
        d = int(ts[i]) // 86400
        day_pnl[d] = day_pnl.get(d, 0.0) + pnl
        trades.append(dict(entry_ts=pos["ts"], exit_ts=int(ts[i]), entry=pos["fill"], exit=fill, qty=pos["qty"],
                           pnl=pnl, fees=pos["fee"] + fee, reason=reason))
        pos = None

    for i in range(max(start, strategy.warmup(params)), end):
        if pending is not None and pos is None:
            stop, tp = pending
            pending = None
            if o[i] > stop:
                eq = cash
                acc = Account(equity=eq, cash=cash, peak_equity=peak,
                              realized_today=day_pnl.get(int(ts[i]) // 86400, 0.0), last_entry_ts=last_entry)
                dec = risk.evaluate(OrderRequest(f"bt{i}", symbol, "BUY", o[i], stop, tp, ts=int(ts[i])), acc)
                if dec.approved:
                    fill = buy_fill(o[i], s)
                    fee = fill * dec.qty * s.fee_rate
                    cash -= fill * dec.qty + fee
                    pos = dict(qty=dec.qty, fill=fill, fee=fee, cost=fill * dec.qty + fee, stop=stop, tp=tp,
                               ts=int(ts[i]))
                    last_entry[symbol] = int(ts[i])
        if pos is not None:
            if o[i] <= pos["stop"]:
                close(i, o[i], "stop (hueco)")
            elif l[i] <= pos["stop"]:
                close(i, pos["stop"], "stop-loss")
            elif o[i] >= pos["tp"]:
                close(i, o[i], "objetivo (hueco)")
            elif h[i] >= pos["tp"]:
                close(i, pos["tp"], "objetivo")
            else:
                why = strategy.exit(ind, i, params)
                if why:
                    close(i, cl[i], why)
        if pos is None and pending is None and i < end - 1:
            e = strategy.entry(ind, i, params)
            if e:
                pending = (e[0], e[1])
        eq = cash + (pos["qty"] * cl[i] if pos else 0.0)
        peak = max(peak, eq)
        curve.append(eq)
    if pos is not None:
        close(end - 1, cl[end - 1], "fin del periodo")
        curve[-1] = cash
    return metrics(trades, curve, s)


def metrics(trades: list[dict], curve: list[float], s: Settings) -> dict:
    eq = np.asarray(curve if curve else [s.initial_capital], float)
    peak = np.maximum.accumulate(eq)
    dd = float(np.max(1 - eq / peak)) if len(eq) else 0.0
    pnls = np.asarray([t["pnl"] for t in trades], float)
    wins, losses = pnls[pnls > 0], pnls[pnls <= 0]
    rets = np.diff(eq) / eq[:-1] if len(eq) > 1 else np.zeros(1)
    bars_year = 365 * 86400 / TF_SECONDS.get(s.timeframe, 3600)
    sharpe = float(rets.mean() / rets.std() * math.sqrt(bars_year)) if rets.std() > 0 else 0.0
    gl = float(-losses.sum())
    return dict(
        trades=len(trades), net_pnl=round(float(pnls.sum()) if len(pnls) else 0.0, 4),
        return_pct=round((eq[-1] / s.initial_capital - 1) * 100, 3),
        fees=round(sum(t["fees"] for t in trades), 4),
        win_rate=round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        profit_factor=round(float(wins.sum()) / gl, 3) if gl > 0 else (None if not len(wins) else 99.0),
        expectancy=round(float(pnls.mean()), 4) if len(pnls) else 0.0,
        max_drawdown_pct=round(dd * 100, 2), sharpe=round(sharpe, 2),
        last_trades=trades[-5:],
    )


def optimize(c: dict, strategy: Strategy, s: Settings, split: float = 0.7, min_trades_is: int = 10,
             min_trades_oos: int = 5, progress: Callable[[int, int], None] | None = None, symbol: str = "X") -> dict:
    """Busca parámetros en la muestra (70 %) y valida en datos nunca vistos (30 %)."""
    n = len(c["close"])
    cut = int(n * split)
    sets = list(strategy.param_sets())
    best, best_score = None, -math.inf
    for k, p in enumerate(sets, 1):
        ind = strategy.prepare(c, p)
        m = run_backtest(c, strategy, p, s, 0, cut, symbol, ind)
        if m["trades"] >= min_trades_is:
            score = m["net_pnl"] - 0.5 * m["max_drawdown_pct"] / 100 * s.initial_capital
            if score > best_score:
                best, best_score = (p, m, ind), score
        if progress:
            progress(k, len(sets))
    if best is None:
        return dict(params=strategy.defaults, in_sample=None, out_sample=None, passed=False,
                    reason=f"Ninguna combinación alcanzó {min_trades_is} operaciones en la muestra")
    p, m_is, ind = best
    m_oos = run_backtest(c, strategy, p, s, cut, n, symbol, ind)
    passed = (m_is["net_pnl"] > 0 and m_oos["net_pnl"] > 0 and m_oos["trades"] >= min_trades_oos
              and m_oos["max_drawdown_pct"] <= s.max_drawdown_pct * 100)
    reason = "Validada fuera de muestra" if passed else "No supera la validación fuera de muestra"
    return dict(params=p, in_sample=m_is, out_sample=m_oos, passed=passed, reason=reason, combos=len(sets))


def walk_forward(c: dict, strategy: Strategy, s: Settings, folds: int = 4, train_frac: float = 0.5,
                 progress: Callable[[int, int], None] | None = None, symbol: str = "X") -> dict:
    """Validación en varios tramos: optimiza en una ventana y prueba en el tramo siguiente, nunca visto.

    Con 4 tramos: entrenar en [0, 50 %) → probar 50-62,5 %, y así sucesivamente avanzando en el tiempo.
    Se exige que el conjunto de tramos de prueba sea rentable y estable, no un solo golpe de suerte.
    """
    n = len(c["close"])
    start_test = int(n * train_frac)
    size = (n - start_test) // folds
    sets = list(strategy.param_sets())
    total, done = folds * len(sets), 0
    cache: dict[int, dict] = {}
    fold_res = []
    for f in range(folds):
        t0 = start_test + f * size
        t1 = n if f == folds - 1 else t0 + size
        tr0 = max(0, t0 - start_test)  # ventana deslizante de entrenamiento de tamaño fijo
        best, best_score = None, -math.inf
        for k, p in enumerate(sets):
            ind = cache.setdefault(k, strategy.prepare(c, p))
            m = run_backtest(c, strategy, p, s, tr0, t0, symbol, ind)
            if m["trades"] >= 5:
                score = m["net_pnl"] - 0.5 * m["max_drawdown_pct"] / 100 * s.initial_capital
                if score > best_score:
                    best, best_score = (k, p, m), score
            done += 1
            if progress:
                progress(done, total)
        if best is None:
            fold_res.append(dict(fold=f + 1, params=None, train=None, test=None))
            continue
        k, p, m_tr = best
        m_te = run_backtest(c, strategy, p, s, t0, t1, symbol, cache[k])
        fold_res.append(dict(fold=f + 1, params=p, train=m_tr, test=m_te))
    tests = [r["test"] for r in fold_res if r["test"]]
    net = sum(t["net_pnl"] for t in tests)
    trades = sum(t["trades"] for t in tests)
    pos_folds = sum(1 for t in tests if t["net_pnl"] > 0)
    worst_dd = max((t["max_drawdown_pct"] for t in tests), default=0.0)
    fees = sum(t["fees"] for t in tests)
    # Parámetros para operar a partir de ahora: los elegidos en el último tramo (datos más recientes)
    last_params = next((r["params"] for r in reversed(fold_res) if r["params"]), strategy.defaults)
    passed = (len(tests) == folds and net > 0 and pos_folds >= math.ceil(folds * 0.75)
              and trades >= 20 and worst_dd <= s.max_drawdown_pct * 100)
    summary = dict(trades=trades, net_pnl=round(net, 4), fees=round(fees, 4), positive_folds=pos_folds,
                   folds=folds, max_drawdown_pct=round(worst_dd, 2),
                   win_rate=round(sum(t["win_rate"] * t["trades"] for t in tests) / trades, 1) if trades else 0.0)
    return dict(params=last_params, folds=fold_res, out_sample=summary, passed=passed,
                reason=f"{pos_folds}/{folds} tramos positivos, {trades} operaciones fuera de muestra")


def run_backtest_council(c: dict, strategy: Strategy, params: dict, s: Settings, start: int = 0,
                         end: int | None = None, symbol: str = "X", ctx: dict | None = None,
                         use_entry: bool = True, use_manage: bool = True, rules: dict | None = None) -> dict:
    """Igual que `run_backtest` pero cada compra pasa por el consejo y cada vela abierta se gestiona con él
    (mantener, cerrar, reducir, vender parcial, subir stop). Sin mirar al futuro: el consejo solo usa datos <= i."""
    from .council import entry_council, features, position_council, signal_outcomes
    n = len(c["close"])
    end = n if end is None else min(end, n)
    if ctx is None:
        ind = strategy.prepare(c, params)
        ctx = dict(ind=ind, f=features(c, s), out=signal_outcomes(c, strategy, params, s, ind))
    ind, f, out = ctx["ind"], ctx["f"], ctx["out"]
    risk = RiskEngine(s)
    o, h, l, cl, ts = c["open"], c["high"], c["low"], c["close"], c["ts"]
    cash, peak = s.initial_capital, s.initial_capital
    pos, pending = None, None
    trades, curve, actions = [], [], {}
    day_pnl: dict[int, float] = {}
    last_entry: dict[str, int] = {}

    def sell(i, price, reason, frac=1.0):
        nonlocal cash, pos
        q = pos["qty"] * frac
        fill = sell_fill(price, s)
        gross = fill * q
        fee = gross * s.fee_rate
        cost = pos["cost"] * frac
        pnl = gross - fee - cost
        cash += gross - fee
        d = int(ts[i]) // 86400
        day_pnl[d] = day_pnl.get(d, 0.0) + pnl
        trades.append(dict(entry_ts=pos["ts"], exit_ts=int(ts[i]), pnl=pnl, fees=pos["fee"] * frac + fee,
                           reason=reason))
        if frac >= 0.999:
            pos = None
        else:
            pos["qty"] -= q
            pos["cost"] -= cost
            pos["fee"] -= pos["fee"] * frac
            pos["risk_eur"] *= (1 - frac)
            pos["partial"] = True

    for i in range(max(start, strategy.warmup(params)), end):
        if pending is not None and pos is None:
            stop, tp = pending
            pending = None
            if o[i] > stop:
                acc = Account(equity=cash, cash=cash, peak_equity=peak,
                              realized_today=day_pnl.get(int(ts[i]) // 86400, 0.0), last_entry_ts=last_entry)
                dec = risk.evaluate(OrderRequest(f"bt{i}", symbol, "BUY", o[i], stop, tp, ts=int(ts[i])), acc)
                if dec.approved:
                    fill = buy_fill(o[i], s)
                    fee = fill * dec.qty * s.fee_rate
                    cash -= fill * dec.qty + fee
                    pos = dict(qty=dec.qty, entry_price=fill, fee=fee, entry_fee=fee, cost=fill * dec.qty + fee,
                               stop=stop, tp=tp, ts=int(ts[i]), risk_eur=dec.risk_eur, partial=False)
                    last_entry[symbol] = int(ts[i])
        if pos is not None:
            if o[i] <= pos["stop"]:
                sell(i, o[i], "stop (hueco)")
            elif l[i] <= pos["stop"]:
                sell(i, pos["stop"], "stop-loss")
            elif o[i] >= pos["tp"]:
                sell(i, o[i], "objetivo (hueco)")
            elif h[i] >= pos["tp"]:
                sell(i, pos["tp"], "objetivo")
        if pos is not None and use_manage:
            trail = ind.get("trail")
            v = position_council(f, i, dict(pos, entry_fee=pos["fee"]), s, strategy.exit(ind, i, params),
                                 float(trail[i]) if trail is not None else None, rules=rules)
            a = v["action"]
            actions[a] = actions.get(a, 0) + 1
            if v["new_stop"]:
                pos["stop"] = max(pos["stop"], v["new_stop"])
            if a == "CERRAR":
                sell(i, cl[i], "consejo: cerrar")
            elif a in ("REDUCIR", "VENDER PARCIAL"):
                sell(i, cl[i], f"consejo: {a.lower()}", 0.5)
        if pos is None and pending is None and i < end - 1:
            e = strategy.entry(ind, i, params)
            if e and not use_entry:
                pending = (e[0], e[1])
            elif e:
                acc = Account(equity=cash, cash=cash, peak_equity=peak,
                              realized_today=day_pnl.get(int(ts[i]) // 86400, 0.0), last_entry_ts=last_entry)
                dec = risk.evaluate(OrderRequest(f"bc{i}", symbol, "BUY", cl[i], e[0], e[1], ts=int(ts[i])), acc)
                v = entry_council(f, out, i, cl[i], e[0], e[1], dec, s, rules=rules)
                actions[v["action"]] = actions.get(v["action"], 0) + 1
                if v["action"] == "COMPRAR" or not use_entry:
                    pending = (e[0], e[1])
        eq = cash + (pos["qty"] * cl[i] if pos else 0.0)
        peak = max(peak, eq)
        curve.append(eq)
    if pos is not None:
        sell(end - 1, cl[end - 1], "fin del periodo")
        curve[-1] = cash
    m = metrics(trades, curve, s)
    m["actions"] = actions
    return m
