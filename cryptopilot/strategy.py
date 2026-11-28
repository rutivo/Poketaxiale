"""Estrategias SPOT solo-largo. Mismo código en backtest y en simulación en vivo.

Una estrategia prepara indicadores una vez (`prepare`) y responde por vela cerrada:
  - entry(ind, i, p) -> (stop, take_profit, motivo) | None
  - exit(ind, i, p)  -> motivo | None
"""
from __future__ import annotations

import itertools
import math

import numpy as np

from . import indicators as ta


def _ok(*vals) -> bool:
    return all(v is not None and not math.isnan(v) for v in vals)


class Strategy:
    name = ""
    label = ""
    defaults: dict = {}
    grid: dict = {}

    def warmup(self, p: dict) -> int:
        raise NotImplementedError

    def prepare(self, c: dict, p: dict) -> dict:
        raise NotImplementedError

    def entry(self, ind: dict, i: int, p: dict):
        raise NotImplementedError

    def exit(self, ind: dict, i: int, p: dict):
        return None

    def param_sets(self):
        keys = list(self.grid)
        for combo in itertools.product(*(self.grid[k] for k in keys)):
            yield {**self.defaults, **dict(zip(keys, combo))}


class TrendEMA(Strategy):
    name, label = "trend_ema", "Tendencia (cruce EMA + filtro EMA200 + volumen)"
    defaults = dict(fast=12, slow=26, trend=200, atr_n=14, atr_mult=2.0, rr=2.0, vol_n=20, vol_mult=1.0)
    grid = dict(fast=[8, 12, 20], slow=[26, 50], atr_mult=[1.5, 2.0, 3.0], rr=[1.5, 2.0, 3.0])

    def warmup(self, p):
        return max(p["trend"], p["slow"], p["atr_n"], p["vol_n"]) + 2

    def prepare(self, c, p):
        return dict(c=c["close"], f=ta.ema(c["close"], p["fast"]), s=ta.ema(c["close"], p["slow"]),
                    t=ta.ema(c["close"], p["trend"]), atr=ta.atr(c["high"], c["low"], c["close"], p["atr_n"]),
                    v=np.asarray(c["volume"], float), vs=ta.sma(c["volume"], p["vol_n"]))

    def entry(self, d, i, p):
        if i < 1 or not _ok(d["f"][i], d["s"][i], d["f"][i - 1], d["s"][i - 1], d["t"][i], d["atr"][i], d["vs"][i]):
            return None
        cross = d["f"][i] > d["s"][i] and d["f"][i - 1] <= d["s"][i - 1]
        if cross and d["c"][i] > d["t"][i] and d["v"][i] >= d["vs"][i] * p["vol_mult"]:
            price = d["c"][i]
            stop = price - p["atr_mult"] * d["atr"][i]
            return stop, price + p["rr"] * (price - stop), "Cruce alcista EMA en tendencia con volumen"
        return None

    def exit(self, d, i, p):
        if _ok(d["f"][i], d["s"][i]) and d["f"][i] < d["s"][i]:
            return "Cruce bajista EMA"
        return None


class RsiReversion(Strategy):
    name, label = "rsi_reversion", "Reversión (RSI + Bollinger en tendencia alcista)"
    defaults = dict(rsi_n=14, rsi_low=30, rsi_exit=55, bb_n=20, bb_k=2.0, trend=200, atr_n=14, atr_mult=1.5, rr=2.0)
    grid = dict(rsi_low=[25, 30, 35], rsi_exit=[50, 60], atr_mult=[1.5, 2.5], rr=[1.5, 2.5])

    def warmup(self, p):
        return max(p["trend"], p["bb_n"], p["rsi_n"], p["atr_n"]) + 2

    def prepare(self, c, p):
        lo, mid, _ = ta.bollinger(c["close"], p["bb_n"], p["bb_k"])
        return dict(c=c["close"], rsi=ta.rsi(c["close"], p["rsi_n"]), lo=lo, t=ta.ema(c["close"], p["trend"]),
                    atr=ta.atr(c["high"], c["low"], c["close"], p["atr_n"]))

    def entry(self, d, i, p):
        if not _ok(d["rsi"][i], d["lo"][i], d["t"][i], d["atr"][i]):
            return None
        price = d["c"][i]
        if price > d["t"][i] and d["rsi"][i] < p["rsi_low"] and price < d["lo"][i]:
            stop = price - p["atr_mult"] * d["atr"][i]
            return stop, price + p["rr"] * (price - stop), "RSI sobrevendido bajo banda inferior en tendencia"
        return None

    def exit(self, d, i, p):
        if _ok(d["rsi"][i]) and d["rsi"][i] > p["rsi_exit"]:
            return "RSI recuperado"
        return None


class Breakout(Strategy):
    name, label = "breakout", "Ruptura de máximos (Donchian + filtro de volatilidad)"
    defaults = dict(n=20, atr_n=14, atr_mult=2.0, rr=2.5, max_atr_pct=0.05)
    grid = dict(n=[20, 40, 55], atr_mult=[1.5, 2.5], rr=[2.0, 3.0])

    def warmup(self, p):
        return max(p["n"], p["atr_n"]) + 2

    def prepare(self, c, p):
        hh = ta.rolling_max(c["high"], p["n"])
        ll = ta.rolling_min(c["low"], max(2, p["n"] // 2))
        # Desplazar 1 vela: el canal en i usa solo velas < i
        prev_hh = np.concatenate(([np.nan], hh[:-1]))
        prev_ll = np.concatenate(([np.nan], ll[:-1]))
        return dict(c=c["close"], hh=prev_hh, ll=prev_ll, atr=ta.atr(c["high"], c["low"], c["close"], p["atr_n"]))

    def entry(self, d, i, p):
        if not _ok(d["hh"][i], d["atr"][i]):
            return None
        price = d["c"][i]
        if price > d["hh"][i] and d["atr"][i] / price < p["max_atr_pct"]:
            stop = price - p["atr_mult"] * d["atr"][i]
            return stop, price + p["rr"] * (price - stop), "Ruptura de máximo de canal"
        return None

    def exit(self, d, i, p):
        if _ok(d["ll"][i]) and d["c"][i] < d["ll"][i]:
            return "Pérdida de mínimo de canal"
        return None


class TrendBreakout(Strategy):
    """Ruptura solo en tendencia alcista y salida con stop dinámico (chandelier) para dejar correr ganancias."""
    name, label = "trend_breakout", "Ruptura en tendencia con stop dinámico"
    defaults = dict(n=20, trend=200, atr_n=14, atr_mult=2.5, trail_n=22, trail_mult=3.0, rr=8.0, max_atr_pct=0.08)
    grid = dict(n=[20, 40], atr_mult=[2.0, 3.0], trail_mult=[2.5, 3.5])

    def warmup(self, p):
        return max(p["n"], p["trend"], p["atr_n"], p["trail_n"]) + 2

    def prepare(self, c, p):
        hh = ta.rolling_max(c["high"], p["n"])
        a = ta.atr(c["high"], c["low"], c["close"], p["atr_n"])
        return dict(c=c["close"], hh=np.concatenate(([np.nan], hh[:-1])), t=ta.ema(c["close"], p["trend"]), atr=a,
                    trail=ta.rolling_max(c["close"], p["trail_n"]) - p["trail_mult"] * a)

    def entry(self, d, i, p):
        if not _ok(d["hh"][i], d["atr"][i], d["t"][i]):
            return None
        price = d["c"][i]
        if price > d["hh"][i] and price > d["t"][i] and d["atr"][i] / price < p["max_atr_pct"]:
            stop = price - p["atr_mult"] * d["atr"][i]
            # objetivo lejano: la salida normal es el stop dinámico
            return stop, price + p["rr"] * (price - stop), "Ruptura de máximos en tendencia alcista"
        return None

    def exit(self, d, i, p):
        if _ok(d["trail"][i]) and d["c"][i] < d["trail"][i]:
            return "Stop dinámico (chandelier)"
        return None


STRATEGIES: dict[str, Strategy] = {s.name: s for s in (TrendEMA(), RsiReversion(), Breakout(), TrendBreakout())}
