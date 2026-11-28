"""Configuración central. Todo ajustable por variables de entorno CP_*; sin secretos aquí."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.getenv(name, default)


@dataclass
class Settings:
    # Datos y mercado
    db_path: str = field(default_factory=lambda: _env("CP_DB", "data/cryptopilot.db"))
    exchange: str = field(default_factory=lambda: _env("CP_EXCHANGE", "binance"))
    data_source: str = field(default_factory=lambda: _env("CP_DATA", "exchange"))  # exchange | synthetic
    symbols: tuple[str, ...] = field(
        default_factory=lambda: tuple(s.strip() for s in _env("CP_SYMBOLS", "BTC/EUR,ETH/EUR,SOL/EUR,XRP/EUR,BNB/EUR,ADA/EUR").split(",") if s.strip())
    )
    timeframe: str = field(default_factory=lambda: _env("CP_TIMEFRAME", "1h"))
    tick_seconds: int = field(default_factory=lambda: int(_env("CP_TICK_SECONDS", "120")))
    history_bars: int = 5000

    # Capital y costes de mercado (Binance spot, nivel básico: 0,10 % por lado)
    initial_capital: float = 100.0
    fee_rate: float = field(default_factory=lambda: float(_env("CP_FEE", "0.001")))
    slippage: float = 0.0005

    # Riesgo (el motor de riesgo es la única puerta hacia el bróker)
    profile: str = "prudente"
    risk_pct: float = 0.005  # riesgo por operación como fracción del capital ACTUAL (crece y decrece con él)
    max_open_positions: int = 2
    max_position_pct: float = 0.30
    max_exposure_pct: float = 0.60
    daily_loss_limit_eur: float = 2.0
    max_drawdown_pct: float = 0.10
    min_notional_eur: float = 10.0
    min_stop_pct: float = 0.003
    max_stop_pct: float = 0.15
    min_edge_factor: float = 3.0  # el objetivo debe cubrir 3x el coste ida+vuelta
    symbol_cooldown_s: int = 3600

    # Presupuesto mensual (euros)
    monthly_budget_eur: float = 15.0
    infra_cost_eur: float = field(default_factory=lambda: float(_env("CP_INFRA_EUR", "4.5")))
    llm_budget_eur: float = field(default_factory=lambda: float(_env("CP_LLM_BUDGET_EUR", "2.0")))
    llm_enabled: bool = field(default_factory=lambda: _env("CP_LLM", "0") == "1")
    llm_model: str = "claude-haiku-5-5"
    usd_to_eur: float = field(default_factory=lambda: float(_env("CP_USD_EUR", "0.95")))

    # Enjambre
    max_concurrent_agents: int = 2

    # Servidor
    api_token: str = field(default_factory=lambda: _env("CP_API_TOKEN", ""))
    autostart: bool = True

    # Operativa real: NO existe bróker real en esta versión. Este valor no se lee de entorno a propósito.
    live_trading: bool = False

    # Lo que el usuario puede ajustar desde el panel (simulación)
    CAPITAL_RANGE = (50.0, 100000.0)

    def apply_user(self, capital: float, profile: str) -> None:
        lo, hi = self.CAPITAL_RANGE
        if not lo <= capital <= hi:
            raise ValueError(f"El capital debe estar entre {lo:.0f} € y {hi:.0f} €")
        if profile not in PROFILES:
            raise ValueError("Perfil desconocido")
        p = PROFILES[profile]
        self.initial_capital = float(capital)
        self.profile = profile
        self.risk_pct = p["risk_pct"]
        self.max_position_pct = p["max_position_pct"]
        self.max_exposure_pct = p["max_exposure_pct"]
        self.max_drawdown_pct = p["max_drawdown_pct"]
        self.daily_loss_limit_eur = p["daily_loss_pct"] * capital

    def validate(self) -> None:
        if self.infra_cost_eur + self.llm_budget_eur > self.monthly_budget_eur:
            raise ValueError(
                f"Presupuesto superado: infraestructura {self.infra_cost_eur} € + IA {self.llm_budget_eur} € "
                f"> {self.monthly_budget_eur} €/mes"
            )
        if self.max_concurrent_agents < 1:
            raise ValueError("max_concurrent_agents debe ser >= 1")


# Perfiles de riesgo. Todos SPOT, sin apalancamiento: la exposición nunca supera el capital.
# Estudio con datos reales (cartera de 6 pares, 1 h, 104 días): prudente +0,09 €/día (caída máx. 10 %);
# 1 %/50 % +0,13 €/día (caída 18 %); 2 % con posición completa PIERDE (−5,6 %); Monte Carlo: 10 % por operación
# ≈ 40 % de probabilidad de perder la mitad en 90 días, 25 % ≈ 50 % de ruina. Por eso no hay perfil "agresivo".
PROFILES = {
    "prudente": dict(label="Prudente", risk_pct=0.005, max_position_pct=0.30, max_exposure_pct=0.60,
                     max_drawdown_pct=0.10, daily_loss_pct=0.02),
    "equilibrado": dict(label="Equilibrado", risk_pct=0.01, max_position_pct=0.50, max_exposure_pct=1.0,
                        max_drawdown_pct=0.20, daily_loss_pct=0.04),
}

TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
