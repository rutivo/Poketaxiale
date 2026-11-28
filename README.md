# CryptoPilot AI

Sistema personal de análisis y trading **SPOT** de criptomonedas, **solo en simulación**, con un enjambre de 5 agentes visible en un centro de mando.

> Sin dinero real. Sin apalancamiento. Sin futuros. No se garantiza ningún beneficio.

## Arquitectura (mínima, un solo proceso)

```
Navegador (HTML+JS, sin compilación)  ⇄  FastAPI (REST + eventos SSE)
                                            │
   ┌──────────── Enjambre (asyncio, máx. 2 agentes activos) ─────────────┐
   │ Nexo·Coordinador → Atlas·Analista → Orion·Estratega → Égida·Auditor │
   │ Vega·Ingeniero (backtest + optimización con validación fuera de muestra)
   └─────────────────────────────────┬───────────────────────────────────┘
                                     ▼
   Motor de trading ── submit() ──► Motor de RIESGO (puro, sin IA) ──► Bróker simulado
        │  protect(): stop-loss / objetivo / drawdown, aunque el enjambre esté parado
        ▼
   SQLite (velas, operaciones, señales, auditoría encadenada por hash, eventos, costes)
        ▲
   Datos: API pública del exchange vía CCXT (sin claves) · o serie sintética para demo
```

| Módulo | Función |
|---|---|
| `cryptopilot/risk.py` | Única puerta hacia el bróker. Riesgo ≤ min(0,50 €, 0,5 % del capital) **incluyendo comisiones**; stop y objetivo obligatorios; máx. 2 posiciones, 30 % por posición, 60 % de exposición; pérdida diaria 2 €; bloqueo por drawdown 10 %; anti‑duplicados (id único + índice SQL); rechaza si las comisiones se comen el objetivo. Las ventas siempre se permiten. |
| `cryptopilot/engine.py` | Ejecución simulada, protecciones, botón de emergencia (cierra todo y bloquea). |
| `cryptopilot/strategy.py` | 3 estrategias solo‑largo: tendencia EMA, reversión RSI/Bollinger, ruptura Donchian. Mismo código en backtest y en vivo. |
| `cryptopilot/backtest.py` | Comisiones + deslizamiento, ejecución en la apertura siguiente (sin mirar al futuro), stop prioritario. Optimiza en el 70 % y **valida en el 30 % no visto**; solo se activa una estrategia si supera esa validación. |
| `cryptopilot/swarm.py` | Agentes con estados reales (trabajando, pensando, comunicando, esperando, completado, error). Cada estado se emite donde ocurre el trabajo. No repite análisis si no hay vela nueva. |
| `cryptopilot/llm.py` | IA externa **opcional y desactivada** (Claude Haiku 5.5). Solo texto, nunca órdenes. Tope mensual comprobado *antes* de cada llamada. |
| `cryptopilot/phases.py` | Fases 1‑6. Nunca avanza sola; la 6 (dinero real) está bloqueada en código. |

## Presupuesto mensual (tope 15 €)

| Concepto | Coste | Nota |
|---|---|---|
| Servidor | 0–5 € | VPS pequeño (~4,5 €/mes) o gratis en tu PC / capa gratuita. Configurable con `CP_INFRA_EUR`. |
| Datos de mercado | 0 € | API pública, sin claves. |
| IA externa | 0 € por defecto | Tope `CP_LLM_BUDGET_EUR` (2 €). Haiku 5.5: 0,10 $/0,50 $ por millón de tokens → una consulta ≈ 0,0003 €. |
| **Total previsto** | **≈ 4,5 €** | La app se niega a arrancar si infraestructura + IA > 15 €. |

## Binance vs Kraken (spot)

| | Binance | Kraken |
|---|---|---|
| Comisión base | 0,10 % por lado | 0,25 % maker / 0,40 % taker |
| Coste ida+vuelta en 25 € | ≈ 0,05 € | ≈ 0,16 € (taker) |
| Testnet spot | Sí | No pública (solo futuros) |
| Pares en EUR | Sí | Sí |

Notas: Kraken solo entrega las últimas 720 velas por intervalo (poco para backtesting). Para leer datos de Binance la app usa su servidor oficial de solo datos públicos `data-api.binance.vision`, que evita bloqueos por país (`CP_BINANCE_MIRROR=0` para desactivarlo).

**Recomendación:** Binance para simulación y testnet (comisiones ~3 veces menores, decisivo con 100 €). Antes de la fase 6 hay que verificar comisiones vigentes y situación regulatoria en tu país (MiCA). Para cambiar: `CP_EXCHANGE=kraken CP_FEE=0.004`.

## Arrancar

```bash
pip install -r requirements.txt
# Demo sin internet (datos sintéticos, claramente marcados en el panel):
CP_DATA=synthetic uvicorn cryptopilot.api:app --host 127.0.0.1 --port 8000
# Datos reales de Binance (sin claves, solo lectura pública):
uvicorn cryptopilot.api:app --host 127.0.0.1 --port 8000
```
Abrir `http://127.0.0.1:8000`. En un servidor, usar `CP_API_TOKEN=<clave larga>` y entrar con `?token=…`, o acceder por túnel SSH.

Pruebas: `python -m pytest -q`

## Variables útiles

`CP_SYMBOLS` (BTC/EUR,ETH/EUR) · `CP_TIMEFRAME` (1h) · `CP_TICK_SECONDS` (120) · `CP_DB` · `CP_LLM=1` para activar IA externa (requiere `ANTHROPIC_API_KEY` en el entorno, nunca en el código).

## Fases y requisitos antes de dinero real

1 Arquitectura y simulación · 2 Backtesting · 3 Paper trading · 4 Testnet · 5 Auditoría · 6 Real (solo con tu autorización).
Requisitos que el panel comprueba: ≥ 8 semanas, ≥ 100 operaciones, beneficio neto > 0, drawdown ≤ 10 %, 0 errores críticos, validación fuera de muestra. Esta versión **no tiene bróker real**: no puede operar con dinero aunque se cumplan.
