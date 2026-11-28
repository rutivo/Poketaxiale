"""Motor de riesgo independiente. Función pura: no depende de IA ni de red.

Toda orden pasa por `RiskEngine.evaluate`. No existe parámetro para saltárselo.
Las ventas (cierres) siempre se permiten porque reducen riesgo.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import Settings


@dataclass
class Account:
    equity: float
    cash: float
    peak_equity: float
    open_positions: dict[str, float] = field(default_factory=dict)  # símbolo -> valor actual (€)
    realized_today: float = 0.0
    kill_switch: bool = False
    known_client_ids: set[str] = field(default_factory=set)
    last_entry_ts: dict[str, int] = field(default_factory=dict)  # símbolo -> ts última entrada


@dataclass
class OrderRequest:
    client_id: str
    symbol: str
    side: str  # BUY | SELL
    price: float
    stop: float = 0.0
    take_profit: float = 0.0
    ts: int = 0
    mode: str = "paper"


@dataclass
class Decision:
    approved: bool
    reason: str
    qty: float = 0.0
    notional: float = 0.0
    risk_eur: float = 0.0


class RiskEngine:
    def __init__(self, s: Settings):
        self.s = s

    def risk_budget(self, equity: float) -> float:
        # Riesgo elegido, reducido en proporción si el capital baja (nunca aumenta solo)
        return max(0.0, self.s.risk_per_trade_eur * min(1.0, equity / self.s.initial_capital))

    def round_trip_cost_pct(self) -> float:
        return 2 * (self.s.fee_rate + self.s.slippage)

    def evaluate(self, r: OrderRequest, a: Account) -> Decision:
        s = self.s
        if r.mode != "paper" or s.live_trading:
            return Decision(False, "Operativa real desactivada: solo simulación")
        if r.side == "SELL":
            if r.symbol not in a.open_positions:
                return Decision(False, "No hay posición abierta que cerrar (spot, sin cortos)")
            return Decision(True, "Cierre permitido: reduce riesgo")
        if r.side != "BUY":
            return Decision(False, "Lado desconocido")
        if a.kill_switch:
            return Decision(False, "Botón de emergencia activo")
        if r.client_id in a.known_client_ids:
            return Decision(False, "Orden duplicada (mismo identificador)")
        if r.symbol in a.open_positions:
            return Decision(False, "Ya hay una posición abierta en este par")
        last = a.last_entry_ts.get(r.symbol)
        if last is not None and r.ts and r.ts - last < s.symbol_cooldown_s:
            return Decision(False, "Enfriamiento activo en este par")
        if len(a.open_positions) >= s.max_open_positions:
            return Decision(False, f"Máximo de {s.max_open_positions} posiciones abiertas")
        if a.peak_equity > 0 and 1 - a.equity / a.peak_equity >= s.max_drawdown_pct:
            return Decision(False, f"Drawdown >= {s.max_drawdown_pct:.0%}: entradas bloqueadas")
        if -a.realized_today >= s.daily_loss_limit_eur:
            return Decision(False, f"Límite de pérdida diaria ({s.daily_loss_limit_eur} €) alcanzado")
        if not (r.price > 0 and 0 < r.stop < r.price):
            return Decision(False, "Stop-loss obligatorio y por debajo del precio")
        dist = (r.price - r.stop) / r.price
        if dist < s.min_stop_pct or dist > s.max_stop_pct:
            return Decision(False, f"Distancia de stop {dist:.2%} fuera de rango")
        if not r.take_profit or r.take_profit <= r.price:
            return Decision(False, "Objetivo de beneficio obligatorio")
        if (r.take_profit - r.price) / r.price < s.min_edge_factor * self.round_trip_cost_pct():
            return Decision(False, "Las comisiones se comerían el beneficio esperado")

        entry = r.price * (1 + s.slippage)
        exit_ = r.stop * (1 - s.slippage)
        loss_per_unit = entry - exit_ + s.fee_rate * (entry + exit_)
        budget = self.risk_budget(a.equity)
        qty = budget / loss_per_unit
        exposure = sum(a.open_positions.values())
        cap = min(qty * entry,
                  s.max_position_pct * a.equity,
                  s.max_exposure_pct * a.equity - exposure,
                  a.cash / (1 + s.fee_rate))
        if cap < s.min_notional_eur:
            return Decision(False, f"Tamaño {max(cap, 0):.2f} € menor que el mínimo {s.min_notional_eur} €")
        qty = cap / entry
        return Decision(True, "Aprobada", qty=qty, notional=cap, risk_eur=qty * loss_per_unit)
