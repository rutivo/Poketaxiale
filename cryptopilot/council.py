"""Consejo del enjambre: análisis obligatorio antes de comprar y gestión inteligente de posiciones abiertas.

Principios:
  - Todas las probabilidades son FRECUENCIAS HISTÓRICAS del propio activo, calculadas solo con datos anteriores
    al momento de la decisión (sin mirar al futuro). Si la muestra es pequeña, se dice y se actúa con prudencia.
  - El stop-loss original es una protección absoluta: el consejo puede cerrar antes, subir el stop o vender una
    parte, pero NUNCA bajar el stop, ni comprar más para promediar, ni ampliar límites para recuperar pérdidas.
  - Ante la duda, no operar.
Funciones puras sobre arrays: se usan igual en simulación en vivo y en backtest.
"""
from __future__ import annotations

import math

import numpy as np

from . import indicators as ta
from .broker import buy_fill, sell_fill
from .config import TF_SECONDS, Settings
from .strategy import Strategy

MIN_SIGNALS = 12        # operaciones históricas mínimas de la misma estrategia para estimar probabilidades
MIN_ANALOGS = 30        # situaciones parecidas mínimas para estimar escenarios
MIN_EV_R = 0.10         # valor esperado mínimo (en múltiplos del riesgo, neto de comisiones) para comprar
MIN_ROOM_R = 1.5        # recorrido mínimo hasta la resistencia, en múltiplos del riesgo
MIN_LIQ_EUR = 50_000.0  # volumen negociado en 24 h por debajo del cual hay riesgo de manipulación
PIVOT = 5               # velas a cada lado para considerar un máximo/mínimo como soporte/resistencia

# Qué reglas pueden VETAR o ACTUAR (el resto solo informa). Fijadas por validación fuera de muestra:
# ver README, «Consejo del enjambre: validación».
RULES = dict(
    room_veto=False,      # vetar por poco recorrido hasta la resistencia
    ev_veto=False,        # vetar si el valor esperado histórico de la estrategia es bajo
    ev_negative_veto=False,  # vetar si hay evidencia de valor esperado histórico negativo (validación: empeora)
    market_veto=False,    # vetar en tendencia bajista (validación: empeora)
    manipulation_veto=True,  # vetar con baja liquidez o vela anómala (seguridad, no rentabilidad)
    trend_thesis=False,   # dar la tesis por rota si la tendencia se gira, sin señal de la estrategia (empeora)
    scenario_exits=False, # cerrar/reducir posiciones según escenarios históricos
    raise_stop=False,     # subir el stop (equilibrio / dinámico) por decisión del consejo
    partial_take=False,   # vender la mitad con beneficio >= 2R
)


def horizon(s: Settings) -> int:
    """Horizonte de los escenarios: ~1 día en 1 h, ~2 días en 4 h, nunca menos de 6 velas."""
    return max(6, int(round(86400 / TF_SECONDS.get(s.timeframe, 3600))))


def wilson_low(k: int, n: int, z: float = 1.64) -> float:
    if n == 0:
        return 0.0
    p = k / n
    d = 1 + z * z / n
    return max(0.0, (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / d)


# ---------------------------------------------------------------- Rasgos y escenarios
def features(c: dict, s: Settings) -> dict:
    H = horizon(s)
    cl, hi, lo = c["close"], c["high"], c["low"]
    n = len(cl)
    e50, e200 = ta.ema(cl, 50), ta.ema(cl, 200)
    atr = ta.atr(hi, lo, cl, 14)
    atr_pct = atr / cl
    ret = np.full(n, np.nan)
    ret[H:] = cl[H:] / cl[:-H] - 1
    thr = atr_pct * math.sqrt(H)
    bucket = np.where(ret < -thr, 0, np.where(ret > thr, 2, 1))
    key = np.where(np.isnan(e200) | np.isnan(ret) | np.isnan(atr_pct), -1, (cl > e200).astype(int) * 3 + bucket)
    fwd = np.full(n, np.nan)
    fwd[:-H] = cl[H:] / cl[:-H] - 1
    w = 2 * PIVOT + 1
    rmax, rmin = ta.rolling_max(hi, w), ta.rolling_min(lo, w)
    piv_hi = np.zeros(n, bool)
    piv_lo = np.zeros(n, bool)
    piv_hi[PIVOT:n - PIVOT] = hi[PIVOT:n - PIVOT] == rmax[2 * PIVOT:]
    piv_lo[PIVOT:n - PIVOT] = lo[PIVOT:n - PIVOT] == rmin[2 * PIVOT:]
    slope = np.full(n, np.nan)
    slope[H:] = e200[H:] / e200[:-H] - 1
    vol_sma = ta.sma(c["volume"], 20)
    liq = ta.sma(cl * c["volume"], H) * H  # euros negociados en el último día aprox.
    return dict(H=H, close=cl, high=hi, low=lo, e50=e50, e200=e200, atr=atr, atr_pct=atr_pct, key=key, fwd=fwd,
                piv_hi=piv_hi, piv_lo=piv_lo, slope=slope, vol=c["volume"], vol_sma=vol_sma, liq=liq)


def market_view(f: dict, i: int) -> dict:
    """Analista: tendencia, volatilidad, volumen, soportes/resistencias, liquidez y riesgo de manipulación."""
    p = f["close"][i]
    e50, e200, sl = f["e50"][i], f["e200"][i], f["slope"][i]
    if any(map(math.isnan, (e50, e200, sl))):
        return dict(ok=False, trend="desconocida", text="Historial insuficiente para analizar la tendencia")
    trend = ("alcista" if p > e50 > e200 and sl > 0 else "bajista" if p < e50 < e200 else "lateral")
    # Pivotes confirmados: solo los que tienen PIVOT velas a la derecha anteriores a i
    lo_i = max(0, i - 300)
    ph = np.flatnonzero(f["piv_hi"][lo_i:i - PIVOT + 1]) + lo_i
    pl = np.flatnonzero(f["piv_lo"][lo_i:i - PIVOT + 1]) + lo_i
    res_c = f["high"][ph][f["high"][ph] > p * 1.001]
    sup_c = f["low"][pl][f["low"][pl] < p * 0.999]
    resistance = float(res_c.min()) if len(res_c) else None
    support = float(sup_c.max()) if len(sup_c) else None
    atr_pct = float(f["atr_pct"][i])
    vr = float(f["vol"][i] / f["vol_sma"][i]) if f["vol_sma"][i] else float("nan")
    liq = float(f["liq"][i])
    spike = (f["high"][i] - f["low"][i]) > 8 * f["atr"][i]  # anomalía extrema (las rupturas normales superan 4 ATR)
    manip = "alto" if liq < MIN_LIQ_EUR or spike else "bajo"
    ok = trend != "bajista" and manip == "bajo"
    text = (f"Tendencia {trend}; volatilidad {atr_pct:.2%} por vela; volumen x{vr:.1f}; "
            f"soporte {_fmt(support)}, resistencia {_fmt(resistance)}; liquidez 24 h {liq:,.0f} €; "
            f"riesgo de manipulación {manip}. Noticias: sin fuente configurada, no se valoran.")
    return dict(ok=ok, trend=trend, atr_pct=atr_pct, vol_ratio=vr, support=support, resistance=resistance,
                liquidity_eur=liq, manipulation=manip, text=text)


def scenarios(f: dict, i: int, level_ratio: float | None = None) -> dict:
    """Escenarios A (recuperación/subida), B (lateral), C (continúa la caída) a `H` velas vista,
    por frecuencia en situaciones históricas parecidas (misma tendencia e impulso) anteriores a i."""
    H = f["H"]
    k = f["key"][i]
    end = i - H  # el resultado de j se conoce en j+H; debe ser <= i
    if k < 0 or end <= 0:
        return dict(n=0)
    js = np.flatnonzero(f["key"][:end] == k)
    fwd = f["fwd"][js]
    ok = ~np.isnan(fwd)
    js, fwd = js[ok], fwd[ok]
    n = len(fwd)
    if n == 0:
        return dict(n=0)
    band = float(f["atr_pct"][i]) * math.sqrt(H) * 0.5
    out = dict(n=n, H=H, band=band, pA=float(np.mean(fwd > band)), pB=float(np.mean(np.abs(fwd) <= band)),
               pC=float(np.mean(fwd < -band)), mean=float(fwd.mean()), q10=float(np.quantile(fwd, 0.1)),
               q90=float(np.quantile(fwd, 0.9)))
    if level_ratio is not None:
        # ¿Con qué frecuencia y en cuánto tiempo se alcanzó ese nivel (p. ej. el precio de equilibrio)?
        horizon_max = 3 * H
        js2 = js[js + horizon_max < i][-1500:]
        times = []
        for j in js2:
            hit = np.flatnonzero(f["high"][j + 1:j + 1 + horizon_max] >= f["close"][j] * level_ratio)
            times.append(hit[0] + 1 if len(hit) else -1)
        times = np.asarray(times)
        if len(times):
            reached = times[times > 0]
            out.update(recover_n=len(times), recover_p=float(len(reached) / len(times)),
                       recover_bars=float(np.median(reached)) if len(reached) else None, recover_max=horizon_max)
    return out


# ---------------------------------------------------------------- Historial de la estrategia
def signal_outcomes(c: dict, st: Strategy, p: dict, s: Settings, ind: dict | None = None) -> dict:
    """Resultado (en múltiplos del riesgo, neto de comisiones) de CADA señal histórica, simulada por separado.
    `exit` indica la vela en la que se conoció el resultado: solo se usan las que terminaron antes de decidir."""
    ind = ind if ind is not None else st.prepare(c, p)
    o, h, l, cl = c["open"], c["high"], c["low"], c["close"]
    n = len(cl)
    sig, ex, rr = [], [], []
    for j in range(st.warmup(p), n - 1):
        e = st.entry(ind, j, p)
        if not e:
            continue
        stop, tp = e[0], e[1]
        if o[j + 1] <= stop:
            continue
        ein = buy_fill(o[j + 1], s)
        risk_u = ein - sell_fill(stop, s) + s.fee_rate * (ein + sell_fill(stop, s))
        px = None
        for k in range(j + 1, n):
            if o[k] <= stop:
                px = o[k]
            elif l[k] <= stop:
                px = stop
            elif o[k] >= tp:
                px = o[k]
            elif h[k] >= tp:
                px = tp
            elif k > j + 1 and st.exit(ind, k, p):
                px = cl[k]
            if px is not None:
                xo = sell_fill(px, s)
                sig.append(j)
                ex.append(k)
                rr.append((xo - ein - s.fee_rate * (ein + xo)) / risk_u)
                break
    return dict(sig=np.asarray(sig, int), exit=np.asarray(ex, int), r=np.asarray(rr, float))


def strategy_stats(out: dict, i: int) -> dict:
    done = out["exit"] < i
    r = out["r"][done]
    n = len(r)
    if n == 0:
        return dict(n=0)
    wins = r[r > 0]
    losses = r[r <= 0]
    return dict(n=n, p=float(len(wins) / n), p_low=wilson_low(len(wins), n), ev_r=float(r.mean()),
                avg_win=float(wins.mean()) if len(wins) else 0.0, avg_loss=float(losses.mean()) if len(losses) else 0.0)


# ---------------------------------------------------------------- Decisiones
def _fmt(v) -> str:
    return "—" if v is None else f"{v:,.4g}"


def entry_council(f: dict, out: dict, i: int, price: float, stop: float, tp: float, decision, s: Settings,
                  risk_eur: float | None = None, rules: dict | None = None) -> dict:
    """Consejo antes de comprar. `decision` es la respuesta del motor de riesgo (Auditor)."""
    R = {**RULES, **(rules or {})}
    mv = market_view(f, i)
    st = strategy_stats(out, i)
    sc = scenarios(f, i)
    votes = {}
    manip = mv.get("manipulation") == "alto"
    votes["analista"] = dict(ok=not ((R["market_veto"] and not mv["ok"]) or (R["manipulation_veto"] and manip)),
                             text=mv["text"])

    if st.get("n", 0) < MIN_SIGNALS:
        votes["estratega"] = dict(ok=not R["ev_veto"], text=f"Solo {st.get('n', 0)} señales históricas comparables "
                                                           f"(mínimo {MIN_SIGNALS}): no se puede estimar la probabilidad.")
    else:
        up = f"; a {sc['H']} velas: sube {sc['pA']:.0%}, lateral {sc['pB']:.0%}, baja {sc['pC']:.0%} (n={sc['n']})" \
            if sc.get("n", 0) >= MIN_ANALOGS else ""
        votes["estratega"] = dict(
            ok=(st["ev_r"] >= MIN_EV_R) if R["ev_veto"] else not (
                R["ev_negative_veto"] and st["n"] >= 2 * MIN_SIGNALS and st["ev_r"] < 0),
            text=(f"{st['n']} señales previas: acierto {st['p']:.0%} (mín. prudente {st['p_low']:.0%}), "
                  f"ganancia media {st['avg_win']:+.2f}R, pérdida media {st['avg_loss']:+.2f}R, "
                  f"valor esperado {st['ev_r']:+.2f}R neto{up}."))

    risk = risk_eur if risk_eur is not None else getattr(decision, "risk_eur", 0.0)
    notional = getattr(decision, "notional", 0.0)
    fees = notional * s.fee_rate * 2
    room = (mv["resistance"] - price) / (price - stop) if mv.get("resistance") and price > stop else None
    eng_ok = room is None or room >= MIN_ROOM_R or not R["room_veto"]
    votes["ingeniero"] = dict(
        ok=eng_ok,
        text=(f"Tamaño {notional:.2f} €, riesgo {risk:.2f} €, comisiones ida+vuelta ≈ {fees:.3f} €; "
              f"stop {stop:,.4g} ({(price - stop) / price:.2%}); "
              + (f"recorrido hasta resistencia {room:.1f}R" if room is not None else "sin resistencia cercana")
              + ("" if room is None or room >= MIN_ROOM_R else f" (< {MIN_ROOM_R}R: poco margen)")))
    votes["auditor"] = dict(ok=bool(decision.approved), veto=not decision.approved,
                            text=("Dentro de límites" if decision.approved else f"VETO: {decision.reason}"))

    INFO = " — INFORMATIVO: este criterio no veta porque en la validación fuera de muestra vetar por él empeoró el resultado"
    if st.get("n", 0) >= MIN_SIGNALS and st["ev_r"] < MIN_EV_R and votes["estratega"]["ok"]:
        votes["estratega"]["text"] += INFO
        votes["estratega"]["warn"] = True
    if room is not None and room < MIN_ROOM_R and votes["ingeniero"]["ok"]:
        votes["ingeniero"]["text"] += INFO
        votes["ingeniero"]["warn"] = True
    if not mv["ok"] and votes["analista"]["ok"]:
        votes["analista"]["text"] += INFO
        votes["analista"]["warn"] = True
    buy = all(v["ok"] for v in votes.values())
    ev_eur = (st.get("ev_r", 0.0) * risk) if st.get("n", 0) else 0.0
    reasons = [f"{k}: {v['text']}" for k, v in votes.items() if not v["ok"]]
    warns = [k for k, v in votes.items() if v.get("warn")]
    votes["coordinador"] = dict(ok=buy, text=(("COMPRAR: sin vetos" + (f"; avisos de {', '.join(warns)}" if warns else
                                                                      "; todos los criterios a favor")) if buy else
                                              "NO COMPRAR: " + "; ".join(r.split(':')[0] for r in reasons) +
                                              " en contra"))
    return dict(kind="entrada", action="COMPRAR" if buy else "NO COMPRAR", votes=votes,
                probability=st.get("p"), max_risk=risk if buy else 0.0, expected_eur=ev_eur if buy else 0.0,
                alternatives=(["No comprar / esperar"] if buy else ["Comprar"]),
                stats=dict(strategy=st, scenarios=sc, market={k: v for k, v in mv.items() if k != "text"}))


def position_council(f: dict, i: int, trade: dict, s: Settings, exit_signal: str | None,
                     trail_level: float | None, best_alt_ev_r: float | None = None, rules: dict | None = None) -> dict:
    """Consejo sobre una posición abierta: mantener, cerrar, reducir o subir el stop."""
    R = {**RULES, **(rules or {})}
    price = float(f["close"][i])
    qty, entry, stop = trade["qty"], trade["entry_price"], trade["stop"]
    risk_u = (trade.get("risk_eur") or 0) / qty if qty else 0
    net_now = sell_fill(price, s) * (1 - s.fee_rate) * qty - entry * qty - trade["entry_fee"]
    r_now = net_now / (risk_u * qty) if risk_u > 0 else 0.0
    breakeven = (entry * qty + trade["entry_fee"]) / (qty * (1 - s.slippage) * (1 - s.fee_rate))
    mv = market_view(f, i)
    losing = net_now < 0
    sc = scenarios(f, i, level_ratio=(breakeven / price) if losing else None)
    enough = sc.get("n", 0) >= MIN_ANALOGS
    trend_broken = mv.get("trend") == "bajista" or math.isnan(f["e200"][i]) or price <= f["e200"][i]
    thesis_ok = not exit_signal and not (R["trend_thesis"] and trend_broken)
    value = qty * price
    ev_hold = value * sc["mean"] if enough else None
    extra_loss = value * sc["q10"] if enough else None
    to_stop = -qty * max(0.0, price - stop)

    votes = {"analista": dict(ok=thesis_ok, text=mv.get("text", ""))}
    if enough:
        rec = ""
        if losing and sc.get("recover_n"):
            rb = sc.get("recover_bars")
            rec = (f"; volvió al precio de equilibrio en {sc['recover_p']:.0%} de casos parecidos"
                   + (f", mediana {rb:.0f} velas" if rb else "") + f" (máx. {sc['recover_max']})")
        votes["estratega"] = dict(
            ok=sc["mean"] >= 0,
            text=(f"Escenarios a {sc['H']} velas (n={sc['n']}): A sube {sc['pA']:.0%}, B lateral {sc['pB']:.0%}, "
                  f"C baja {sc['pC']:.0%}; rentabilidad media {sc['mean']:+.2%}{rec}."))
    else:
        votes["estratega"] = dict(ok=True, text=f"Solo {sc.get('n', 0)} situaciones parecidas: sin estimación fiable.")
    alt = f"; mejor alternativa disponible {best_alt_ev_r:+.2f}R" if best_alt_ev_r is not None else ""
    votes["ingeniero"] = dict(
        ok=True, text=(f"Resultado neto actual {net_now:+.2f} € ({r_now:+.2f}R). Mantener: valor esperado "
                       f"{_fmt_eur(ev_hold)}, pérdida adicional posible (10 % peor) {_fmt_eur(extra_loss)}, "
                       f"máximo hasta el stop {to_stop:+.2f} €. Cerrar: 0 € adicional. Mantener no cuesta "
                       f"comisiones extra en spot{alt}."))
    votes["auditor"] = dict(ok=True, text=f"Stop {stop:,.4g} intocable hacia abajo; sin promediar a la baja.")

    action, why, new_stop = "MANTENER", "", None
    if not thesis_ok:
        action, why = "CERRAR", ("señal de salida de la estrategia: " + exit_signal) if exit_signal \
            else "la tesis de inversión ya no es válida (tendencia rota)"
    elif losing and not R["scenario_exits"]:
        why = ("la estrategia no ha dado señal de salida; el stop original protege. Validación: cerrar antes "
               "por escenarios empeoró el resultado")
    elif losing:
        if not enough:
            why = "datos insuficientes; el stop original sigue protegiendo"
        elif sc["mean"] < 0 and sc["pC"] >= sc["pA"] + 0.10:
            action, why = "CERRAR", "el escenario de más caídas es claramente más probable que la recuperación"
        elif sc["mean"] < 0 and not trade.get("partial"):
            action, why = "REDUCIR", "valor esperado negativo pero incierto: se reduce a la mitad"
        else:
            why = "la recuperación es al menos tan probable como la caída; no se mantiene solo por recuperar"
    else:
        cands = [stop]
        if trail_level and not math.isnan(trail_level):
            cands.append(trail_level)
        if r_now >= 1.0:
            cands.append(breakeven)
        best = max(c for c in cands if c < price * 0.998) if any(c < price * 0.998 for c in cands) else stop
        if best > stop * 1.0005 and R["raise_stop"]:
            new_stop = best
        if R["partial_take"] and enough and r_now >= 2.0 and not trade.get("partial") and sc["pC"] >= sc["pA"]:
            action, why = "VENDER PARCIAL", "beneficio ≥ 2R y riesgo de retroceso ≥ potencial: se asegura la mitad"
        elif R["scenario_exits"] and enough and sc["mean"] < 0 and sc["pC"] >= sc["pA"] + 0.15:
            action, why = "CERRAR", "el riesgo de devolver el beneficio supera el potencial adicional"
        else:
            why = "tendencia favorable: se deja correr; la salida la da el stop dinámico de la estrategia"
    if action == "MANTENER" and new_stop:
        action = "MANTENER + SUBIR STOP"
    votes["coordinador"] = dict(ok=True, text=f"{action}: {why}")
    return dict(kind="gestion", action=action, votes=votes, new_stop=new_stop, r_now=r_now, net_now=net_now,
                probability=sc.get("pA") if enough else None, max_risk=-to_stop, expected_eur=ev_hold or 0.0,
                alternatives=[a for a in ("MANTENER", "CERRAR", "REDUCIR") if not action.startswith(a)],
                stats=dict(scenarios=sc, thesis_ok=thesis_ok))


def _fmt_eur(v) -> str:
    return "sin estimación" if v is None else f"{v:+.2f} €"
