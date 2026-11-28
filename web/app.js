"use strict";
// CryptoPilot AI · panel. Sin dependencias. Los robots solo cambian con eventos reales del servidor.
const $ = (s, el = document) => el.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const eur = (v, d = 2) => (v == null || isNaN(v) ? "—" : Number(v).toLocaleString("es-ES", { minimumFractionDigits: d, maximumFractionDigits: d }) + " €");
const signed = (v) => (v > 0 ? "+" : "") + eur(v);
const cls = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
const hhmm = (ts) => new Date(ts * 1000).toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const dt = (ts) => (ts ? new Date(ts * 1000).toLocaleString("es-ES", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—");

let TOKEN = "";
try { TOKEN = new URLSearchParams(location.search).get("token") || sessionStorage.getItem("cp_token") || ""; if (TOKEN) sessionStorage.setItem("cp_token", TOKEN); } catch (_) {}
async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { "Content-Type": "application/json", ...(TOKEN ? { "X-Token": TOKEN } : {}), ...(opts.headers || {}) } });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || r.statusText);
  return data;
}

const POS = { coordinador: [50, 50], analista: [17, 22], estratega: [83, 22], auditor: [83, 78], ingeniero: [17, 78] };
const LINKS = [["coordinador", "analista"], ["coordinador", "estratega"], ["coordinador", "auditor"], ["coordinador", "ingeniero"],
  ["analista", "estratega"], ["estratega", "auditor"], ["ingeniero", "estratega"]];
const STATE_LABEL = { trabajando: "Trabajando", pensando: "Pensando", comunicando: "Comunicando", esperando: "Esperando", completado: "Completado", error: "Error" };
let S = null, agents = {}, symbol = null, openAgent = null;

// ---------- Enjambre ----------
function robotSVG(color) {
  const node = $("#robot-tpl").content.firstElementChild.cloneNode(true);
  node.style.setProperty("--c", color);
  return node;
}
function buildStage(list) {
  const stage = $("#stage"); stage.innerHTML = "";
  const svg = $("#links");
  svg.innerHTML = LINKS.map(([a, b]) => `<line id="ln-${a}-${b}" x1="${POS[a][0] * 10}" y1="${POS[a][1] * 5.6}" x2="${POS[b][0] * 10}" y2="${POS[b][1] * 5.6}"/>`).join("");
  for (const a of list) {
    const b = document.createElement("button");
    b.className = "robot"; b.id = "rb-" + a.id; b.style.setProperty("--c", a.color);
    b.style.left = POS[a.id][0] + "%"; b.style.top = POS[a.id][1] + "%";
    b.setAttribute("aria-label", `${a.name}, ${a.role}`);
    b.append(robotSVG(a.color));
    b.insertAdjacentHTML("beforeend", `<div class="nm">${esc(a.name)}</div><div class="rl">${esc(a.role)}</div><span class="st"></span><div class="pr"><i></i></div><div class="tk"></div>`);
    b.onclick = () => openDrawer(a.id);
    stage.append(b);
  }
}
function paintAgent(a) {
  const el = $("#rb-" + a.id); if (!el) return;
  el.className = "robot st-" + a.state;
  $(".st", el).textContent = STATE_LABEL[a.state] || a.state;
  $(".pr i", el).style.width = Math.round((a.progress || 0) * 100) + "%";
  $(".tk", el).textContent = a.task || "";
  el.title = a.message || "";
  if (openAgent === a.id) renderDrawer();
}
function linkFor(a, b) { return $(`#ln-${a}-${b}`) || $(`#ln-${b}-${a}`); }
function animateMessage(src, dst) {
  const ln = linkFor(src, dst); if (!ln || !POS[src] || !POS[dst]) return;
  ln.classList.add("hot");
  const [x1, y1, x2, y2] = [POS[src][0] * 10, POS[src][1] * 5.6, POS[dst][0] * 10, POS[dst][1] * 5.6];
  const dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
  dot.setAttribute("r", "6"); dot.setAttribute("class", "packet"); $("#links").append(dot);
  const t0 = performance.now(), dur = matchMedia("(prefers-reduced-motion: reduce)").matches ? 1 : 800;
  (function step(t) {
    const k = Math.min(1, (t - t0) / dur);
    dot.setAttribute("cx", x1 + (x2 - x1) * k); dot.setAttribute("cy", y1 + (y2 - y1) * k);
    if (k < 1) requestAnimationFrame(step); else { dot.remove(); setTimeout(() => ln.classList.remove("hot"), 400); }
  })(t0);
}
function feed(ev) {
  const name = (id) => (agents[id] ? agents[id].name : id || "Sistema");
  let who = name(ev.agent), text = ev.message || "";
  if (ev.kind === "message") who = `${name(ev.agent)} → ${name(ev.target)}`;
  if (!text) return;
  const li = document.createElement("li");
  li.innerHTML = `<time>${hhmm(ev.ts)}</time><span class="who">${esc(who)}</span><span>${esc(text)}</span>`;
  const f = $("#feed"); f.prepend(li);
  while (f.children.length > 80) f.lastChild.remove();
}
function onEvent(ev) {
  if (ev.kind === "state" && agents[ev.agent]) {
    const a = agents[ev.agent];
    Object.assign(a, { state: ev.state, task: ev.task ?? a.task, progress: ev.progress ?? a.progress });
    if (ev.message) a.message = ev.message;
    if (ev.tokens_in) { a.tokens_in += ev.tokens_in; a.tokens_out += ev.tokens_out; a.cost_eur += ev.cost_eur; }
    paintAgent(a);
    $("#swarm-active").textContent = `${ev.active ?? "?"}/${S?.swarm.max_active ?? 2} agentes activos`;
    if (ev.state === "error") feed(ev);
  } else if (ev.kind === "message") { animateMessage(ev.agent, ev.target); feed(ev); }
  else { feed(ev); if (["trade", "cycle", "swarm", "system"].includes(ev.kind)) { refresh(); loadCouncil(); loadLearning(); } }
}
function connect() {
  const es = new EventSource("/api/events" + (TOKEN ? "?token=" + encodeURIComponent(TOKEN) : ""));
  es.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (_) {} };
  es.onerror = () => { $("#pill-bot").className = "pill warn"; $("#pill-bot").textContent = "Reconectando…"; };
  es.onopen = () => refresh();
}

// ---------- Panel lateral ----------
async function openDrawer(id) {
  openAgent = id; $("#drawer").classList.add("open"); $("#drawer").setAttribute("aria-hidden", "false");
  renderDrawer();
  try {
    const rows = await api(`/api/history?agent=${id}&limit=40`);
    const box = $("#drawer-hist"); if (!box || openAgent !== id) return;
    box.innerHTML = rows.filter((r) => r.message).map((r) => `<li><time>${hhmm(r.ts)}</time><span>${esc(r.kind === "message" ? (r.agent === id ? "→ " + (agents[r.target]?.name || r.target) : "← " + (agents[r.agent]?.name || r.agent)) + ": " + r.message : r.message)}</span></li>`).join("") || `<li class="empty">Sin actividad registrada</li>`;
  } catch (e) { /* historial opcional */ }
}
function renderDrawer() {
  const a = agents[openAgent]; if (!a) return;
  const body = $("#drawer-body");
  const keep = $("#drawer-hist")?.innerHTML || "";
  body.innerHTML = `<div class="head st-${a.state}"></div>
    <div class="stats">
      <div>Estado<b>${esc(STATE_LABEL[a.state])}</b></div><div>Progreso<b>${Math.round((a.progress || 0) * 100)} %</b></div>
      <div>Tareas completadas<b>${a.tasks_done}</b></div><div>Errores<b>${a.errors}</b></div>
      <div>Tokens (entrada/salida)<b>${a.tokens_in} / ${a.tokens_out}</b></div><div>Coste<b>${eur(a.cost_eur, 4)}</b></div>
    </div>
    <h3>Tarea actual</h3><div>${esc(a.task)}</div>
    <h3>Último resultado</h3><div class="muted">${esc(a.message || "—")}</div>
    <h3>Historial</h3><ol class="feed" id="drawer-hist" style="max-height:none">${keep}</ol>`;
  const head = $(".head", body);
  head.append(robotSVG(a.color));
  head.insertAdjacentHTML("beforeend", `<div><div class="nm" style="font-size:18px;font-weight:600">${esc(a.name)}</div><div class="muted">${esc(a.role)}</div></div>`);
}
$("#drawer-close").onclick = () => { openAgent = null; $("#drawer").classList.remove("open"); $("#drawer").setAttribute("aria-hidden", "true"); };
document.addEventListener("keydown", (e) => e.key === "Escape" && $("#drawer-close").click());

// ---------- Datos del panel ----------
function table(el, head, rows, empty) {
  el.innerHTML = rows.length ? `<thead><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody>` : `<tr><td class="empty">${empty}</td></tr>`;
}
function meter(label, val, max, fmt) {
  const pct = max > 0 ? Math.min(100, (val / max) * 100) : 0;
  return `<div class="meter"><div><span>${label}</span><span>${fmt(val)} / ${fmt(max)}</span></div><div class="bar ${pct >= 80 ? "bad" : ""}"><i style="width:${pct}%"></i></div></div>`;
}
function render(s) {
  S = s;
  const pnl = s.equity - s.capital_initial;
  $("#k-equity").textContent = eur(s.equity);
  $("#k-equity-sub").textContent = `Caja ${eur(s.cash)} · inicial ${eur(s.capital_initial)}`;
  $("#k-pnl").innerHTML = `<span class="${cls(pnl)}">${signed(pnl)}</span>`;
  $("#k-pnl-sub").textContent = `Realizado ${signed(s.realized)} · abierto ${signed(s.unrealized)}`;
  $("#k-risk").textContent = eur(s.open_risk);
  $("#k-risk-sub").textContent = `Exposición ${eur(s.exposure)} · DD ${s.drawdown_pct.toFixed(1)} %`;
  const c = s.costs;
  $("#k-budget").textContent = `${eur(c.total)} / ${eur(c.budget, 0)}`;
  $("#k-budget-bar").style.width = Math.min(100, (c.total / c.budget) * 100) + "%";
  $("#k-tokens").textContent = `${(c.tokens_in + c.tokens_out).toLocaleString("es-ES")} tokens`;
  $("#k-tokens-sub").textContent = `${eur(c.llm_spent, 4)} · ${c.llm_enabled ? "IA activa" : "IA desactivada"}`;

  $("#pill-data").textContent = s.data_source + (s.data_error ? " · sin conexión" : "");
  $("#pill-data").className = "pill " + (s.data_error ? "bad" : "");
  $("#pill-phase").textContent = `Fase ${s.phase.current}: ${s.phase.names[s.phase.current]}`;
  const bot = s.kill_switch ? ["bad", "Bot bloqueado (emergencia)"] : s.swarm.status === "activo" ? ["ok", "Bot activo"] : ["warn", "Enjambre " + s.swarm.status];
  $("#pill-bot").className = "pill " + bot[0]; $("#pill-bot").textContent = bot[1];
  const ban = $("#banner");
  ban.classList.toggle("hidden", !s.kill_switch && !s.data_error);
  ban.innerHTML = s.kill_switch ? `Emergencia activa: no se abren operaciones. <button class="btn" id="btn-rearm">Rearmar</button>` : s.data_error ? `No hay datos de mercado: ${esc(s.data_error)}. No se opera con datos dudosos.` : "";
  $("#btn-rearm")?.addEventListener("click", rearm);

  if (!Object.keys(agents).length) { s.swarm.agents.forEach((a) => (agents[a.id] = { ...a })); buildStage(s.swarm.agents); }
  else s.swarm.agents.forEach((a) => Object.assign(agents[a.id], a));
  Object.values(agents).forEach(paintAgent);
  $("#swarm-active").textContent = `${s.swarm.active}/${s.swarm.max_active} agentes activos`;

  table($("#t-open"), ["Par", "Cantidad", "Entrada", "Actual", "Stop", "Objetivo", "Riesgo"], s.open.map((t) => [esc(t.symbol), t.qty.toFixed(6), eur(t.entry_price), eur(t.price), eur(t.stop), eur(t.take_profit), eur(t.risk_eur)]), "Sin operaciones abiertas");
  table($("#t-signals"), ["Vela", "Par", "Acción", "Estado", "Motivo"], s.signals.map((g) => [dt(g.ts), esc(g.symbol), g.action === "BUY" ? "Compra" : "Venta", `<span class="tag ${g.decision === "aprobada" ? "ok" : g.decision === "rechazada" ? "bad" : "wait"}" title="${esc(g.decision_reason)}">${esc(g.decision)}</span>`, esc(g.decision_reason || g.reason)]), "Aún no hay señales");
  table($("#t-hist"), ["Cierre", "Par", "Estrategia", "Entrada", "Salida", "Comisiones", "Resultado", "Motivo"], s.history.map((t) => [dt(t.exit_ts), esc(t.symbol), esc(t.strategy), eur(t.entry_price), eur(t.exit_price), eur(t.entry_fee + t.exit_fee, 3), `<span class="${cls(t.pnl)}">${signed(t.pnl)}</span>`, esc(t.exit_reason)]), "Sin operaciones cerradas");

  const cap = $("#cfg-cap"), rk = $("#cfg-risk");
  if (!rk.options.length) rk.innerHTML = Object.entries(s.settings.profiles).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
  if (document.activeElement !== cap && document.activeElement !== rk) { cap.value = s.settings.capital; rk.value = s.settings.profile; }
  const L = s.limits;
  $("#risk").innerHTML = meter("Pérdida hoy", Math.max(0, -s.realized_today), L.daily_loss, eur) + meter("Drawdown", Math.max(0, s.drawdown_pct), L.max_dd, (v) => v.toFixed(1) + " %") + meter("Exposición", s.exposure, L.max_exposure, eur) + meter("Posiciones", s.open.length, L.max_open, (v) => String(v)) +
    `<div class="rowline"><span>Riesgo máx. por operación</span><b>${eur(L.risk_per_trade)}</b></div><div class="rowline"><span>Botón de emergencia</span><b class="${s.kill_switch ? "neg" : "pos"}">${s.kill_switch ? "ACTIVO" : "Inactivo"}</b></div><div class="rowline"><span>Dinero real</span><b class="pos">Desactivado</b></div>`;
  $("#costs").innerHTML = meter("Gasto total del mes", c.total, c.budget, eur) +
    `<div class="rowline"><span>Infraestructura (estimada)</span><b>${eur(c.infra)}</b></div><div class="rowline"><span>IA externa (real)</span><b>${eur(c.llm_spent, 4)} / ${eur(c.llm_cap)}</b></div><div class="rowline"><span>Datos de mercado</span><b>0,00 € (API pública)</b></div><div class="muted" style="margin-top:6px">${esc(c.llm_status)}</div>`;

  $("#strats").innerHTML = Object.entries(s.strategies).map(([sym, v]) => `<div class="strat"><b>${esc(sym)}</b> · ${esc(v.label)}<br><span class="tag ${v.validated ? "ok" : "wait"}">${v.validated ? "Validada fuera de muestra" : "Candidata en simulación (sin validar)"}</span><div class="muted" style="margin-top:4px">${esc(Object.entries(v.params).map(([k, x]) => k + "=" + x).join(" · "))}</div></div>`).join("");
  const m = (x) => (x ? `${x.positive_folds != null ? x.positive_folds + "/" + x.folds + " tramos + · " : ""}${x.trades} op · <span class="${cls(x.net_pnl)}">${signed(x.net_pnl)}</span> · DD ${x.max_drawdown_pct}% · acierto ${x.win_rate}%` : "—");
  table($("#t-bt"), ["Fecha", "Par", "Estrategia", "Entrenamiento (último tramo)", "Fuera de muestra (4 tramos)", "Resultado"], s.backtests.slice(0, 24).map((b) => [dt(b.ts), esc(b.symbol), esc(b.strategy), m(b.in_sample), m(b.out_sample), `<span class="tag ${b.passed ? "ok" : "bad"}">${b.passed ? "Supera" : "No supera"}</span>`]), "Sin backtests todavía");

  const ph = s.phase;
  $("#phases").innerHTML = `<div class="phases">${Object.entries(ph.names).map(([k, n]) => `<div class="ph ${+k === ph.current ? "on" : +k < ph.current ? "done" : ""}">${k}. ${esc(n)}</div>`).join("")}</div><h3>Requisitos antes de considerar dinero real</h3><div class="crit">${ph.criteria.map((x) => `<div>${x.ok ? "✅" : "⬜"} ${esc(x.label)} — <b>${esc(x.value)}</b></div>`).join("")}</div>`;

  const tabs = $("#sym-tabs");
  if (!tabs.children.length) {
    s.symbols.forEach((sym) => { const b = document.createElement("button"); b.textContent = sym; b.onclick = () => { symbol = sym; drawChart(); }; tabs.append(b); });
    $("#bt-sym").innerHTML = s.symbols.map((x) => `<option>${esc(x)}</option>`).join("");
    $("#bt-strat").innerHTML += Object.entries(s.strategies_available).map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("");
    symbol = s.symbols[0]; drawChart();
  }
}
let refreshing = null;
function refresh() {
  if (refreshing) return refreshing;
  refreshing = api("/api/state").then(render).catch((e) => { $("#pill-bot").className = "pill bad"; $("#pill-bot").textContent = "Sin conexión con el servidor"; }).finally(() => (refreshing = null));
  return refreshing;
}

// ---------- Consejo y aprendizaje ----------
const AG = { analista: "Atlas · Analista", estratega: "Orion · Estratega", ingeniero: "Vega · Ingeniero", auditor: "Égida · Auditor", coordinador: "Nexo · Coordinador" };
const pct = (v) => (v == null ? "—" : Math.round(v * 100) + " %");
async function loadCouncil() {
  let rows;
  try { rows = await api("/api/decisions?limit=25"); } catch (_) { return; }
  const open = new Set([...document.querySelectorAll("#council details[open]")].map((d) => d.dataset.id));
  $("#council").innerHTML = rows.length ? rows.map((d) => {
    const tagc = d.action === "COMPRAR" ? "ok" : d.action.startsWith("NO") ? "wait" : d.action === "CERRAR" ? "bad" : "";
    const res = d.evaluated_ts ? `<span class="tag ${d.correct === 1 ? "ok" : d.correct === 0 ? "bad" : ""}">${esc(d.lesson || "evaluada")}</span>` : `<span class="meta">pendiente de evaluar</span>`;
    const votes = Object.entries(d.votes || {}).map(([k, v]) => `<div class="vote"><b class="${!v.ok ? "no" : v.warn ? "" : "yes"}">${esc(AG[k] || k)}${v.veto ? " · VETO" : v.warn ? " · aviso" : ""}</b><span>${esc(v.text)}</span></div>`).join("");
    return `<details class="dec" data-id="${d.id}" ${open.has(String(d.id)) ? "open" : ""}><summary><span class="tag ${tagc}">${esc(d.action)}</span><b>${esc(d.symbol)}</b><span class="meta">${dt(d.ts)} · prob. ${d.kind === "entrada" ? "acierto" : "subida"} ${pct(d.probability)} · riesgo máx. ${eur(d.max_risk)} · esperado ${eur(d.expected_eur)}</span>${res}</summary>${votes}<div class="vote"><b>Alternativas descartadas</b><span>${esc((d.alternatives || []).join(", ") || "—")}</span></div></details>`;
  }).join("") : `<div class="empty">Aún no hay decisiones. El consejo se reúne con cada vela nueva.</div>`;
}
async function loadLearning() {
  let L;
  try { L = await api("/api/learning"); } catch (_) { return; }
  const box = (t, x, extra) => `<div class="box">${t}<b>${x.n ? pct(x.accuracy) : "—"}</b><span class="muted">${x.n} evaluadas${extra || ""}</span></div>`;
  const bh = L.benchmark_equity;
  $("#learning").innerHTML =
    box("Acierto al comprar", L.buys, L.buys.n ? ` · prob. prevista ${pct(L.buys.predicted_p)} · ${L.buys.avg_r != null ? L.buys.avg_r.toFixed(2) + "R medio" : ""}` : "") +
    box("Acierto al NO comprar", L.skips, " · acierto = la señal habría perdido") +
    box("Acierto al gestionar", L.manage, " · mantener/cerrar frente al precio posterior") +
    `<div class="box">Frente a comprar y mantener<b class="${cls(L.equity - (bh || L.equity))}">${bh ? signed(L.equity - bh) : "—"}</b><span class="muted">CryptoPilot ${eur(L.equity)} · referencia ${eur(bh)}</span></div>` +
    `<div class="box lessons"><span class="muted">${esc(L.note)} Decisiones: ${L.total} (${L.pending} pendientes).</span>${(L.lessons || []).map((x) => `<div class="vote"><b>${esc(x.symbol)} · ${esc(x.action)}</b><span>${esc(x.lesson)}</span></div>`).join("")}</div>`;
}

// ---------- Testnet ----------
let TN = null;
async function loadTestnet(check = false) {
  try { TN = await api("/api/testnet" + (check ? "?check=true" : "")); } catch (e) { $("#tn-status").textContent = e.message; return; }
  const st = TN.configured ? (TN.connected ? "Conectado al Testnet ✅" : check ? "Sin conexión: " + (TN.error || "—") : "Claves guardadas") : "Sin claves";
  const bal = Object.entries(TN.balances || {}).map(([a, v]) => `${a} ${Number(v).toLocaleString("es-ES", { maximumFractionDigits: 6 })}`).join(" · ");
  const map = Object.entries(TN.symbols || {}).map(([a, b]) => `${a}→${b || "no disponible"}`).join(" · ");
  const s = TN.stats || {};
  $("#tn-status").innerHTML = `<b>${esc(st)}</b> · espejo <b class="${TN.enabled ? "pos" : ""}">${TN.enabled ? "ACTIVO" : "desactivado"}</b>${TN.error && !check ? " · último error: " + esc(TN.error) : ""}<br>${bal ? "Saldo de prueba: " + esc(bal) + "<br>" : ""}${map ? "Pares: " + esc(map) + "<br>" : ""}Órdenes: ${s.n || 0} (${s.ok || 0} correctas)${s.latency_ms ? " · latencia media " + Math.round(s.latency_ms) + " ms" : ""}${s.avg_price_gap != null ? " · diferencia media de precio con la simulación " + (s.avg_price_gap * 100).toFixed(2) + " %" : ""}`;
  $("#tn-toggle").textContent = TN.enabled ? "Desactivar espejo" : "Activar espejo";
  table($("#t-tn"), ["Hora", "Par", "Testnet", "Lado", "Cantidad", "Estado", "Precio simulación", "Precio Testnet", "Comisión", "ms"], (TN.orders || []).map((o) => [dt(o.ts), esc(o.symbol), esc(o.testnet_symbol || "—"), o.side === "BUY" ? "Compra" : "Venta", Number(o.qty).toFixed(6), o.status === "OK" ? `<span class="tag ok">OK</span>` : `<span class="tag bad" title="${esc(o.error)}">${esc(o.error || "error")}</span>`, o.paper_price != null ? Number(o.paper_price).toLocaleString("es-ES") : "—", o.fill_price != null ? Number(o.fill_price).toLocaleString("es-ES") : "—", o.fee != null ? `${o.fee} ${esc(o.fee_asset || "")}` : "—", o.latency_ms ?? "—"]), "Aún no hay órdenes en el Testnet");
}
const tnMsg = (t) => ($("#tn-msg").textContent = t);
$("#tn-form").onsubmit = async (e) => {
  e.preventDefault();
  tnMsg("Guardando y probando…");
  try {
    const r = await api("/api/testnet/keys", { method: "POST", body: JSON.stringify({ api_key: $("#tn-key").value, secret: $("#tn-secret").value }) });
    $("#tn-key").value = $("#tn-secret").value = "";
    tnMsg(r.ok ? "Claves guardadas y conexión correcta. Ya puedes activar el espejo." : "Claves guardadas, pero sin conexión: " + (r.error || ""));
  } catch (err) { tnMsg(err.message); }
  loadTestnet();
};
$("#tn-check").onclick = async () => { tnMsg("Comprobando…"); await loadTestnet(true); tnMsg(TN?.connected ? "Conexión correcta" : "Sin conexión: " + (TN?.error || "")); };
$("#tn-test").onclick = async () => {
  tnMsg("Enviando orden de prueba (Binance la valida pero no la ejecuta)…");
  try { const r = await api("/api/testnet/test-order", { method: "POST" }); tnMsg(`Orden de prueba aceptada por Binance Testnet: compra ${r.qty} ${r.symbol} a ~${r.price}`); }
  catch (err) { tnMsg("La orden de prueba falló: " + err.message); }
};
$("#tn-toggle").onclick = async () => {
  const on = !(TN && TN.enabled);
  tnMsg(on ? "Activando…" : "Desactivando…");
  try { await api("/api/testnet/enable", { method: "POST", body: JSON.stringify({ enabled: on }) }); tnMsg(on ? "Espejo activo: las próximas órdenes simuladas se repetirán en el Testnet." : "Espejo desactivado."); }
  catch (err) { tnMsg(err.message); }
  loadTestnet();
};
$("#tn-del").onclick = async () => {
  if (!confirm("¿Borrar las claves del Testnet de este PC?")) return;
  await api("/api/testnet/keys", { method: "DELETE" }).catch(() => {}); tnMsg("Claves borradas."); loadTestnet();
};

// ---------- Gráfica ----------
async function drawChart() {
  [...$("#sym-tabs").children].forEach((b) => b.classList.toggle("on", b.textContent === symbol));
  const cv = $("#chart");
  let d;
  try { d = await api(`/api/candles?symbol=${encodeURIComponent(symbol)}&limit=120`); } catch (e) { return; }
  const dpr = window.devicePixelRatio || 1, W = cv.clientWidth, H = cv.clientHeight;
  cv.width = W * dpr; cv.height = H * dpr;
  const g = cv.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  const C = d.candles; if (!C.length) { $("#chart-info").textContent = "Sin datos aún"; return; }
  const pad = { l: 8, r: 64, t: 10, b: 18 };
  const lo = Math.min(...C.map((c) => c[3])), hi = Math.max(...C.map((c) => c[2]));
  const y = (p) => pad.t + (hi - p) / (hi - lo || 1) * (H - pad.t - pad.b);
  const step = (W - pad.l - pad.r) / C.length, x = (i) => pad.l + i * step + step / 2;
  g.strokeStyle = "#16223f"; g.fillStyle = "#8193c2"; g.font = "11px system-ui"; g.lineWidth = 1;
  for (let k = 0; k <= 4; k++) { const p = lo + (hi - lo) * k / 4, yy = y(p); g.beginPath(); g.moveTo(pad.l, yy); g.lineTo(W - pad.r, yy); g.stroke(); g.fillText(p.toLocaleString("es-ES", { maximumFractionDigits: 2 }), W - pad.r + 6, yy + 4); }
  C.forEach((c, i) => {
    const up = c[4] >= c[1]; g.strokeStyle = g.fillStyle = up ? "#22d3ee" : "#a78bfa";
    g.beginPath(); g.moveTo(x(i), y(c[2])); g.lineTo(x(i), y(c[3])); g.stroke();
    const top = y(Math.max(c[1], c[4])), h = Math.max(1, Math.abs(y(c[1]) - y(c[4])));
    g.fillRect(x(i) - Math.max(1, step * 0.35), top, Math.max(2, step * 0.7), h);
  });
  const line = (arr, col) => { g.strokeStyle = col; g.lineWidth = 1.6; g.beginPath(); let st = false; arr.forEach((v, i) => { if (v == null) return; st ? g.lineTo(x(i), y(v)) : g.moveTo(x(i), y(v)); st = true; }); g.stroke(); };
  line(d.ema_fast, "#22d3eeaa"); line(d.ema_slow, "#a78bfacc");
  const t0 = C[0][0], tf = C.length > 1 ? C[1][0] - C[0][0] : 3600, idx = (ts) => Math.floor((ts - t0) / tf);
  g.fillStyle = "#fff";
  d.trades.forEach((t) => {
    [[t.entry_ts, t.entry_price, 1], [t.exit_ts, t.exit_price, -1]].forEach(([ts, p, dir]) => {
      if (!ts || !p) return; const i = idx(ts); if (i < 0 || i >= C.length) return;
      g.beginPath(); const yy = y(p); g.moveTo(x(i), yy + dir * 2); g.lineTo(x(i) - 5, yy + dir * 10); g.lineTo(x(i) + 5, yy + dir * 10); g.fill();
    });
  });
  const last = C[C.length - 1];
  $("#chart-info").textContent = `${S?.timeframe || ""} · último cierre ${last[4].toLocaleString("es-ES")} · ${dt(last[0])}`;
}
addEventListener("resize", () => { clearTimeout(window._rz); window._rz = setTimeout(drawChart, 200); });

// ---------- Acciones ----------
document.querySelectorAll("[data-sw]").forEach((b) => (b.onclick = async () => {
  b.disabled = true;
  try { const r = await api("/api/swarm/" + b.dataset.sw, { method: "POST" }); if (r.message) feed({ ts: Date.now() / 1000, message: r.message }); await refresh(); }
  catch (e) { feed({ ts: Date.now() / 1000, message: e.message }); } finally { b.disabled = false; }
}));
$("#btn-emergency").onclick = async () => {
  if (!confirm("¿Activar emergencia? Se cerrarán todas las posiciones simuladas y se bloquearán nuevas entradas.")) return;
  try { await api("/api/emergency", { method: "POST" }); await refresh(); } catch (e) { alert(e.message); }
};
async function rearm() {
  const t = prompt("Para rearmar el bot escribe REARMAR"); if (t == null) return;
  try { await api("/api/emergency/reset", { method: "POST", body: JSON.stringify({ confirm: t }) }); await refresh(); } catch (e) { alert(e.message); }
}
$("#btn-bt").onclick = async () => {
  try { const r = await api("/api/backtest", { method: "POST", body: JSON.stringify({ symbol: $("#bt-sym").value, strategy: $("#bt-strat").value || null }) }); feed({ ts: Date.now() / 1000, message: r.message }); }
  catch (e) { feed({ ts: Date.now() / 1000, message: e.message }); }
};
$("#cfg").onsubmit = async (e) => {
  e.preventDefault();
  const capital = parseFloat($("#cfg-cap").value), profile = $("#cfg-risk").value;
  let confirmText = "";
  if (S && Math.abs(capital - S.settings.capital) > 1e-9) {
    confirmText = prompt(`Cambiar el capital a ${eur(capital)} reinicia la simulación: se cierran las posiciones simuladas y lo anterior queda archivado. Escribe REINICIAR para confirmar`);
    if (confirmText == null) return;
  }
  try {
    const r = await api("/api/settings", { method: "POST", body: JSON.stringify({ capital, profile, confirm: confirmText }) });
    $("#cfg-msg").textContent = `Guardado: perfil ${r.profile} (${(r.risk_pct * 100).toFixed(1)} % del capital por operación), pérdida máxima diaria ${eur(r.daily_loss)}, freno al ${(r.max_dd * 100).toFixed(0)} % de caída${r.restarted ? " · simulación reiniciada" : ""}.`;
    refresh();
  } catch (err) { $("#cfg-msg").textContent = err.message; }
};
$("#ask").onsubmit = async (e) => {
  e.preventDefault(); const q = $("#ask-q").value.trim(); if (!q) return;
  $("#ask-out").textContent = "…";
  try { const r = await api("/api/ask", { method: "POST", body: JSON.stringify({ question: q }) }); $("#ask-out").textContent = r.text + (r.used_llm ? `\n(${r.tokens_in + r.tokens_out} tokens · ${eur(r.cost_eur, 4)})` : ""); refresh(); }
  catch (err) { $("#ask-out").textContent = err.message; }
};

// Historial inicial del feed, luego eventos en vivo. Sondeo ligero solo como respaldo.
api("/api/history?limit=40").then((rows) => rows.reverse().forEach(feed)).catch(() => {});
refresh().then(connect);
loadCouncil(); loadLearning(); loadTestnet();
setInterval(() => { loadCouncil(); loadLearning(); loadTestnet(); }, 60000);
setInterval(refresh, 30000);
setInterval(() => symbol && drawChart(), 60000);
