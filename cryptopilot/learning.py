"""Aprendizaje continuo: compara lo que el consejo predijo con lo que pasó y frente a una referencia sencilla.

Se evalúan TODAS las decisiones, también las de no operar:
  - COMPRAR: resultado neto real de la operación (incluidas ventas parciales).
  - NO COMPRAR: resultado que habría tenido esa señal (simulada, ya conocida). Acierto si habría perdido.
  - Gestión (mantener/cerrar/reducir): qué hizo el precio en el horizonte del escenario.
No cambia reglas por su cuenta: los cambios se validan con backtesting fuera de muestra (sin sobreajuste).
"""
from __future__ import annotations

import json
import time

from .config import TF_SECONDS
from .council import horizon


def evaluate(engine, outcomes_by_symbol: dict | None = None) -> int:
    """Evalúa decisiones pendientes cuyo resultado ya se conoce. Devuelve cuántas se evaluaron."""
    db, s = engine.db, engine.s
    now = int(time.time())
    tf = TF_SECONDS[s.timeframe]
    H = horizon(s)
    n = 0
    for d in db.query("SELECT * FROM decisions WHERE evaluated_ts IS NULL ORDER BY id LIMIT 500"):
        res = None
        if d["kind"] == "entrada" and d["action"] == "COMPRAR":
            t = db.one("SELECT COUNT(*) open_n FROM trades WHERE decision_id=? AND status='OPEN'", (d["id"],))
            rows = db.query("SELECT pnl, risk_eur FROM trades WHERE decision_id=? AND status='CLOSED'", (d["id"],))
            if rows and t["open_n"] == 0:
                pnl = sum(r["pnl"] for r in rows)
                risk = sum(r["risk_eur"] or 0 for r in rows) or None
                res = (pnl, pnl / risk if risk else None, int(pnl > 0),
                       "Acierto: ganó" if pnl > 0 else "Error: perdió (la probabilidad no es certeza)")
            elif not rows and t["open_n"] == 0 and now - d["ts"] > 2 * tf:
                res = (0.0, 0.0, None, "No llegó a ejecutarse")
        elif d["kind"] == "entrada":  # NO COMPRAR: ¿qué habría pasado?
            out = (outcomes_by_symbol or {}).get(d["symbol"])
            if out is not None:
                c_ts = out["ts"]
                hit = [k for k, j in enumerate(out["sig"]) if int(c_ts[j]) == d["candle_ts"]]
                if hit:
                    k = hit[0]
                    if int(c_ts[out["exit"][k]]) <= now:
                        r = float(out["r"][k])
                        res = (None, r, int(r <= 0), "Acierto: habría perdido" if r <= 0 else
                               f"Oportunidad perdida: habría ganado {r:+.2f}R")
                elif now - d["candle_ts"] > 3 * tf:
                    res = (None, None, None, "Señal no comparable")
        else:  # gestión
            target = d["candle_ts"] + (H + 1) * tf
            row = db.one("SELECT close FROM candles WHERE symbol=? AND timeframe=? AND ts>=? ORDER BY ts LIMIT 1",
                         (d["symbol"], s.timeframe, target))
            if row:
                move = row["close"] / d["price"] - 1
                act = d["action"]
                if act.startswith("MANTENER"):
                    ok = move >= 0
                elif act == "CERRAR":
                    ok = move < 0
                else:  # reducir / vender parcial: acierto si el precio no subió con fuerza
                    ok = move < 0.005
                res = (None, move, int(ok), f"Precio {move:+.2%} a {H} velas")
        if res is not None:
            db.execute("UPDATE decisions SET outcome_eur=?, outcome_r=?, correct=?, evaluated_ts=?, lesson=? "
                       "WHERE id=?", (res[0], res[1], res[2], now, res[3], d["id"]))
            n += 1
    return n


def summary(engine) -> dict:
    db, s = engine.db, engine.s
    def stat(where: str) -> dict:
        r = db.one(f"SELECT COUNT(*) n, SUM(correct) ok, AVG(probability) p, AVG(outcome_r) r, "
                   f"SUM(outcome_eur) eur FROM decisions WHERE evaluated_ts IS NOT NULL AND correct IS NOT NULL "
                   f"AND {where}")
        n = r["n"] or 0
        return dict(n=n, accuracy=(r["ok"] or 0) / n if n else None, predicted_p=r["p"], avg_r=r["r"],
                    eur=r["eur"])
    buys = stat("kind='entrada' AND action='COMPRAR'")
    skips = stat("kind='entrada' AND action='NO COMPRAR'")
    manage = stat("kind='gestion'")
    pend = db.one("SELECT COUNT(*) n FROM decisions WHERE evaluated_ts IS NULL")["n"]
    total = db.one("SELECT COUNT(*) n FROM decisions")["n"]
    # Referencia sencilla: repartir el capital a partes iguales y mantener desde el inicio de la simulación
    start = engine.db.kv_get("paper_started") or int(time.time())
    bh_ratio = []
    for sym in s.symbols:
        a = (db.one("SELECT close FROM candles WHERE symbol=? AND timeframe=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                    (sym, s.timeframe, start))
             or db.one("SELECT close FROM candles WHERE symbol=? AND timeframe=? ORDER BY ts LIMIT 1",
                       (sym, s.timeframe)))
        b = engine.market.last_price(sym)
        if a and b:
            bh_ratio.append(b / a["close"])
    bh = s.initial_capital * (sum(bh_ratio) / len(bh_ratio)) if bh_ratio else None
    lessons = db.query("SELECT symbol, action, lesson, correct FROM decisions WHERE evaluated_ts IS NOT NULL "
                       "AND lesson IS NOT NULL AND kind='entrada' ORDER BY evaluated_ts DESC LIMIT 8")
    return dict(total=total, pending=pend, buys=buys, skips=skips, manage=manage, benchmark_equity=bh,
                equity=engine.equity(), lessons=lessons,
                note=("Calibración: compara la probabilidad prevista con el acierto real. Con pocas decisiones "
                      "evaluadas, las diferencias son ruido. Las reglas solo cambian tras validarlas fuera de muestra."))
