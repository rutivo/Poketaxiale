"""IA externa opcional (Claude Haiku 5.5), desactivada por defecto y con tope mensual en euros.

Solo genera TEXTO (resúmenes/respuestas). Nunca crea órdenes: su salida no se interpreta como instrucción.
"""
from __future__ import annotations

import time

from .config import Settings
from .db import DB

# USD por millón de tokens (entrada, salida). Precios de lista para prompts < 100K tokens.
PRICES_USD_PER_MTOK = {"claude-haiku-5-5": (0.10, 0.50)}


class BudgetExceeded(RuntimeError):
    pass


class LLMClient:
    def __init__(self, db: DB, s: Settings, client=None):
        self.db, self.s = db, s
        self._client = client  # inyectable en pruebas

    @staticmethod
    def month() -> str:
        return time.strftime("%Y-%m", time.gmtime())

    def month_spent_eur(self) -> float:
        r = self.db.one("SELECT COALESCE(SUM(cost_eur),0) c FROM llm_usage WHERE month=?", (self.month(),))
        return float(r["c"])

    def month_tokens(self) -> dict:
        r = self.db.one("SELECT COALESCE(SUM(tokens_in),0) i, COALESCE(SUM(tokens_out),0) o FROM llm_usage "
                        "WHERE month=?", (self.month(),))
        return dict(tokens_in=int(r["i"]), tokens_out=int(r["o"]))

    def cost_eur(self, tokens_in: int, tokens_out: int) -> float:
        pin, pout = PRICES_USD_PER_MTOK[self.s.llm_model]
        return (tokens_in * pin + tokens_out * pout) / 1e6 * self.s.usd_to_eur

    def status(self) -> tuple[bool, str]:
        if not self.s.llm_enabled:
            return False, "IA externa desactivada (0 €). Todo funciona con cálculo local."
        if self.month_spent_eur() >= self.s.llm_budget_eur:
            return False, "Tope mensual de IA alcanzado"
        return True, f"Activa ({self.s.llm_model}), tope {self.s.llm_budget_eur:.2f} €/mes"

    def ask(self, agent: str, system: str, prompt: str, max_tokens: int = 600) -> dict:
        ok, why = self.status()
        if not ok:
            raise BudgetExceeded(why)
        # Peor caso estimado antes de llamar (≈3 caracteres por token, prudente)
        worst = self.cost_eur((len(system) + len(prompt)) // 3 + 50, max_tokens)
        if self.month_spent_eur() + worst > self.s.llm_budget_eur:
            raise BudgetExceeded("La llamada podría superar el tope mensual de IA")
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic()
        resp = self._client.messages.create(
            model=self.s.llm_model, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": prompt}], output_config={"effort": "low"},
        )
        tin, tout = int(resp.usage.input_tokens), int(resp.usage.output_tokens)
        cost = self.cost_eur(tin, tout)
        self.db.execute("INSERT INTO llm_usage(ts,month,agent,model,tokens_in,tokens_out,cost_eur) "
                        "VALUES(?,?,?,?,?,?,?)", (int(time.time()), self.month(), agent, self.s.llm_model, tin,
                                                  tout, cost))
        if resp.stop_reason == "refusal":
            text = "El modelo declinó responder a esta consulta."
        else:
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
        return dict(text=text, tokens_in=tin, tokens_out=tout, cost_eur=cost)
