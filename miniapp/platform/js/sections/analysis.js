// Chart Analysis — анализ графиков владельца: монета, таймфрейм, график закрытых свечей Gemini, уровни, решение
// LONG / WAIT с точкой входа, стопом и целью, объяснение, история решений, демоконтур и исторический replay.
// Данные — личный режим владельца (Source Policy: Gemini private_only); реальных заявок нет.
import { el, card, chip, num, usd, ts, table, unavailable, isBad, load, post, busy, toast, invalidate, empty, kpi, kpis, note, rows, row } from "../core.js";

let SYM = "BTCUSD";
let TF = "15m";
let CHARTS = [];
let LWC = null;
const TF_LABEL = { "5m": "5M", "15m": "15M", "1h": "1H", "4h": "4H", "1d": "1D" };

function lib() {
  if (window.LightweightCharts) return Promise.resolve(window.LightweightCharts);
  if (LWC) return LWC;
  LWC = new Promise((res) => {
    const s = document.createElement("script");
    s.src = "/owner/vendor/lightweight-charts.js"; s.async = true;
    s.onload = () => res(window.LightweightCharts || null); s.onerror = () => res(null);
    document.head.append(s);
  });
  return LWC;
}
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
function emaLine(rows, n) {
  const k = 2 / (n + 1), out = []; let e = null;
  rows.forEach((r, i) => { e = e == null ? r[4] : r[4] * k + e * (1 - k); if (i >= n - 1) out.push({ time: r[0] / 1000, value: e }); });
  return out;
}
const tag = (cls, text) => el("span", { class: "chip " + cls }, text);
const actChip = (a) => tag(a === "LONG" ? "ok" : "wait", a || "—");
const sign = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + num(x, 2));
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

function drawChart(LC, box, d) {
  const wrap = el("div", { class: "lwc" }), legend = el("div", { class: "legend" });
  wrap.append(legend); box.append(wrap);
  const up = css("--ok"), dn = css("--bad"), line = css("--line"), tx = css("--tx2"), bg = css("--s1");
  const ch = LC.createChart(wrap, { autoSize: true,
    layout: { background: { type: "solid", color: bg }, textColor: tx, attributionLogo: true, fontFamily: css("--font") },
    grid: { vertLines: { color: line }, horzLines: { color: line } }, crosshair: { mode: LC.CrosshairMode.Normal },
    rightPriceScale: { borderColor: line }, timeScale: { borderColor: line, timeVisible: d.tf !== "1d", secondsVisible: false },
    localization: { locale: "ru-RU", timeFormatter: (t) => new Date(t * 1000).toISOString().replace("T", " ").slice(0, 16) + "Z" } });
  const rws = d.rows;
  const candles = ch.addSeries(LC.CandlestickSeries, { upColor: up, downColor: dn, borderVisible: false, wickUpColor: up, wickDownColor: dn });
  candles.setData(rws.map((r) => ({ time: r[0] / 1000, open: r[1], high: r[2], low: r[3], close: r[4] })));
  const vol = ch.addSeries(LC.HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
  ch.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
  vol.setData(rws.map((r) => ({ time: r[0] / 1000, value: r[5], color: (r[4] >= r[1] ? up : dn) + "66" })));
  const ln = (color, n) => { const s = ch.addSeries(LC.LineSeries, { color, lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false }); s.setData(emaLine(rws, n)); };
  ln(css("--warn"), 20); ln(css("--ac"), 50); ln(css("--tx3") || tx, 200);
  const pl = (price, color, title, style) => price && candles.createPriceLine({ price, color, lineWidth: 1, lineStyle: style ?? 2, axisLabelVisible: true, title });
  for (const l of d.levels || []) pl(l.price, l.kind === "support" ? up : dn, l.title, 3);
  const dec = d.decision;
  if (dec && dec.action === "LONG") { pl(dec.entry, css("--ac"), "вход", 0); pl(dec.stop, dn, "стоп", 0); pl(dec.take, up, "цель", 0); }
  const head = `${d.symbol} · ${TF_LABEL[d.tf]} · ${d.source}`;
  const base = () => legend.replaceChildren(el("b", {}, head), el("br"), `закрытые свечи: ${rws.length} · EMA 20 / 50 / 200 · пунктир — уровни ${TF_LABEL[d.tf]}`);
  base();
  ch.subscribeCrosshairMove((p) => {
    const c = p && p.time ? p.seriesData.get(candles) : null;
    if (!c) return base();
    legend.replaceChildren(el("b", {}, head), el("br"), `${ts(p.time)} · O ${num(c.open, 4)} H ${num(c.high, 4)} L ${num(c.low, 4)} C ${num(c.close, 4)}`);
  });
  ch.timeScale().fitContent();
  CHARTS.push(ch);
}

function tfTable(ctx) {
  const list = ["5m", "15m", "1h", "4h", "1d"].map((t) => ({ t, ...(ctx[t] || {}) }));
  const dir = (r) => (r.trend_dir === 1 ? tag("ok", "вверх") : r.trend_dir === -1 ? tag("bad", "вниз") : tag("wait", "смешанный"));
  return table([
    ["ТФ", (r) => TF_LABEL[r.t]], ["тренд", (r) => (r.status === "ok" ? dir(r) : tag("wait", r.status))],
    ["EMA", (r) => r.trend || r.reason || "—"], ["структура", (r) => r.structure || "—"],
    ["RSI", (r) => num(r.rsi, 1), 1], ["MACD, гист.", (r) => num(r.macd && r.macd.hist, 4), 1],
    ["ATR %", (r) => num(r.atr_pct, 2), 1], ["волатильность", (r) => r.volatility || "—"], ["объём", (r) => r.volume || "—"],
    ["поддержка", (r) => num(r.support, 4), 1], ["сопротивление", (r) => num(r.resistance, 4), 1],
    ["паттерны", (r) => (r.patterns && r.patterns.length ? r.patterns.join(", ") : "—")], ["свечей", (r) => r.bars, 1],
    ["закрытие", (r) => (r.last_close_ms ? ts(r.last_close_ms) : "—")]], list, "нет данных");
}

function decisionCard(dec, d) {
  if (!dec) return card("Решение по 15M", empty("решений ещё не было — нажмите «Анализировать сейчас»"), note("Автоанализ запускается после закрытия каждой свечи 15M (задание signal_desk автопилота владельца)."));
  const b = dec.body || {};
  const checks = (b.checks || []).map((c) => el("li", {}, (c.ok ? "✓ " : "✗ ") + c.step + ": " + c.text));
  const exec = dec.exec_status ? tag(dec.exec_status === "opened" ? "ok" : "wait", dec.exec_status) : "—";
  return card(["Решение по 15M", actChip(dec.action)],
    rows(row("Монета · таймфрейм", `${dec.symbol} · 15M (контекст 1H/4H/1D, уточнение 5M)`),
      row("Сформировано", `${ts(dec.created_at_ms)} · свеча 15M закрыта ${ts(dec.bar_close_ms)} · ${dec.trigger === "auto" ? "автоанализ" : "вручную"}`),
      row("Источник данных", (b.data && b.data.source) || "Gemini"),
      row("Действие", dec.action),
      row("Зона входа", b.entry_zone ? `${num(b.entry_zone[0], 6)} … ${num(b.entry_zone[1], 6)}` : "—"),
      row("Stop Loss", num(dec.stop, 6)), row("Take Profit", num(dec.take, 6)),
      row("R:R до / после издержек", dec.rr_gross == null ? "—" : `${num(dec.rr_gross, 2)} / ${num(dec.rr_net, 2)}`),
      row("Издержки круга (оценка)", b.costs ? `${num(b.costs.round_trip * 100, 2)}% — ${b.costs.source}` : "—"),
      row("Правило · версия", `${dec.strategy} · ${dec.version}`),
      row("Статус проверки правила", (b.validation && b.validation.text) || "—"),
      row("Демоисполнение", el("span", {}, exec, " ", dec.exec_detail || (dec.tradable ? "" : "только анализ (демоисполнение — BTC, ETH, SOL)")))),
    el("h4", {}, "Причина решения"), el("ul", {}, ...(b.reasons || []).map((t) => el("li", {}, t))),
    b.cancel && b.cancel.length ? el("div", {}, el("h4", {}, "Условия отмены"), el("ul", {}, ...b.cancel.map((t) => el("li", {}, t)))) : "",
    el("h4", {}, "Проверки правила (по порядку)"), el("ul", { class: "checks" }, ...checks),
    b.short_setup ? note("Медвежья структура: короткая позиция на споте не моделируется — отдельного виртуального инструмента для short нет.", "warn") : "");
}

function demoCard(m) {
  if (isBad(m)) return card("Демоторговля", unavailable(m));
  const L = m.ledger || {};
  const open = table([["монета", (r) => r.symbol], ["вход", (r) => num(r.entry_price, 6), 1], ["стоп", (r) => num(r.stop_price, 6), 1],
    ["цель", (r) => num(r.take_price, 6), 1], ["объём $", (r) => usd(r.cost_usd), 1], ["комиссия $", (r) => usd(r.entry_fee), 1],
    ["открыта", (r) => ts(r.opened_at * 1000)], ["решение", (r) => r.reason || "—"]], L.open_positions || [], "открытых позиций нет");
  const closed = table([["монета", (r) => r.symbol], ["вход", (r) => num(r.entry_price, 6), 1], ["выход", (r) => num(r.exit_price, 6), 1],
    ["P&L $", (r) => sign(r.pnl_usd), 1], ["комиссии $", (r) => (r.entry_fee == null || r.exit_fee == null ? "—" : usd(r.entry_fee + r.exit_fee)), 1],
    ["закрыта", (r) => ts(r.closed_at * 1000)], ["причина", (r) => r.close_reason || r.reason || "—"]], L.closed_recent || [], "закрытых сделок пока нет");
  const eq = (m.equity || []).slice(-30).reverse();
  return card(["Демоторговля (live forward, контур signals)", tag(m.autopilot ? "ok" : "wait", m.autopilot ? "автопилот работает" : "автопилот не запущен")],
    kpis(kpi("Деньги счёта", usd(L.cash_usd), "капитал " + usd(L.capital_usd)), kpi("Реализованный P&L", sign(L.realized_pnl_usd) + " $", "сегодня " + sign(L.today_realized_usd) + " $"),
      kpi("Комиссии", usd(L.fees_paid_usd), "модель: " + ((L.fee_model && L.fee_model.source) || "Gemini")),
      kpi("Открыто / закрыто", `${(L.open_positions || []).length} / ${(L.closed_recent || []).length}`, "лимиты владельца: позиция ≤ $" + ((L.limits || {}).max_position_usd || "—") + ", ≤ " + ((L.limits || {}).max_open || "—") + " позиций")),
    el("h4", {}, "Открытые позиции"), open, el("h4", {}, "Закрытые сделки"), closed,
    el("h4", {}, "История баланса"), table([["время", (r) => ts(r.t * 1000)], ["монета", (r) => r.symbol], ["P&L $", (r) => sign(r.pnl_usd), 1], ["баланс $", (r) => usd(r.equity_usd), 1]], eq, "закрытых сделок нет — баланс не менялся"),
    note(m.note || ""));
}

function replayCard(m) {
  const r = m && m.replay;
  const btn = el("button", { class: "sm", onclick: (e) => busy(e.currentTarget, async () => {
    try { const j = await post("/api/owner/analysis/replay", { symbols: ["BTCUSD", "ETHUSD", "SOLUSD"] }); toast(`Replay: решений ${j.summary.decisions}, LONG ${j.summary.long_decisions}`, "ok"); invalidate("/api/owner/analysis"); rerender(); }
    catch (err) { toast("Replay не выполнен: " + err.message, "bad"); } }) }, "Запустить replay");
  if (!r) return card(["Исторический replay (не live)", btn], empty("replay ещё не запускался"));
  const s = r.summary || {};
  const per = Object.entries(s.per_symbol || {}).map(([k, v]) => ({ k, ...v }));
  return card(["Исторический replay (не live)", btn],
    note("ИСТОРИЧЕСКИЙ REPLAY — прогон того же правила по закрытым свечам Gemini; не является торговлей на живом рынке и не смешивается с демоконтуром.", "warn"),
    kpis(kpi("Решений", s.decisions), kpi("LONG", s.long_decisions), kpi("Сделок закрыто", s.trades_closed, `плюс ${s.wins ?? "—"} · минус ${s.losses ?? "—"}`), kpi("Итог $ (после комиссий)", sign(s.net_pnl_usd), "вывод: " + (s.verdict || "—"))),
    table([["монета", (x) => x.k], ["решений", (x) => x.decisions, 1], ["LONG", (x) => x.long, 1],
      ["что блокировало", (x) => Object.entries(x.blocked_by || {}).sort((a, b) => b[1] - a[1]).map(([k, n]) => `${k}: ${n}`).join(", ") || "—"],
      ["период", (x) => (x.period ? ts(x.period[0]) + " — " + ts(x.period[1]) : "—")]], per, "нет данных"),
    table([["монета", (t) => t.symbol], ["вход", (t) => ts(t.entry_ms)], ["цена", (t) => num(t.entry, 6), 1], ["выход", (t) => t.exit_reason || t.status],
      ["P&L $", (t) => sign(t.pnl_usd), 1], ["R после издержек", (t) => num(t.net_r, 2), 1]], (r.trades || []).slice().reverse(), "сделок в replay нет"),
    note(`${ts(r.created_at_ms)} · ${s.note || ""}`));
}

export async function render(box, { force, header }) {
  CHARTS.forEach((c) => c.remove()); CHARTS = [];
  const seg = (vals, cur, label, set) => el("div", { class: "seg", role: "group", "aria-label": label }, ...vals.map(([v, t]) =>
    el("button", { class: v === cur ? "active" : "", onclick: () => { set(v); rerender(); } }, t)));
  const runBtn = el("button", { class: "primary", onclick: (e) => busy(e.currentTarget, async () => {
    try { const j = await post("/api/owner/analysis/run", { symbol: SYM }); toast(`${SYM}: ${j.decision.action}${j.decision.already_recorded ? " (эта свеча уже была проанализирована)" : ""}`, j.decision.action === "LONG" ? "ok" : "warn"); invalidate("/api/owner/analysis"); rerender(); }
    catch (err) { toast("Анализ не выполнен: " + err.message, "bad"); } }) }, "Анализировать сейчас");
  header.prepend(seg([["BTCUSD", "BTC"], ["ETHUSD", "ETH"], ["SOLUSD", "SOL"], ["XRPUSD", "XRP"], ["DOGEUSD", "DOGE"]], SYM, "Монета", (v) => { SYM = v; }),
    seg(Object.entries(TF_LABEL), TF, "Таймфрейм", (v) => { TF = v; }), runBtn);
  let d, m, j;
  try { d = await load(`/api/owner/analysis?symbol=${SYM}&tf=${TF}`, 30000, force); } catch (e) { d = { status: "unavailable", reason: e.message }; }
  if (isBad(d)) { box.replaceChildren(card("Анализ графиков", unavailable(d))); return; }
  try { m = await load("/api/owner/analysis/demo", 30000, force); } catch (e) { m = { status: "unavailable", reason: e.message }; }
  try { j = await load("/api/owner/analysis/journal?limit=60", 30000, force); } catch (e) { j = { status: "unavailable", reason: e.message }; }
  const dec = d.decision;
  const chartBox = el("div", { class: "charts" });
  const hist = isBad(j) ? unavailable(j) : table([["свеча 15M", (r) => ts(r.bar_close_ms)], ["монета", (r) => r.symbol], ["решение", (r) => actChip(r.action)],
    ["вход", (r) => num(r.entry, 6), 1], ["стоп", (r) => num(r.stop, 6), 1], ["цель", (r) => num(r.take, 6), 1], ["R:R после изд.", (r) => num(r.rr_net, 2), 1],
    ["исполнение", (r) => r.exec_status || "—"], ["запуск", (r) => (r.trigger === "auto" ? "авто" : r.trigger)], ["причина", (r) => (r.reasons || [])[0] || "—"]],
    j.history, "решений пока нет");
  const cnt = !isBad(j) && j.counts ? j.counts : null;
  const errs = Object.entries(d.errors || {});
  box.replaceChildren(
    kpis(kpi("Решение " + SYM.replace("USD", ""), dec ? dec.action : "—", dec ? "свеча 15M " + ts(dec.bar_close_ms) : "анализа ещё не было", dec && dec.action === "LONG" ? "ok" : "warn"),
      kpi("Цена (Gemini)", d.quote ? num(d.quote.last, 6) : "—", d.spread_bps != null ? `спред ${num(d.spread_bps, 1)} б.п.` : ""),
      kpi("Решений в журнале", cnt ? cnt.total : "—", cnt ? `LONG ${cnt.by_action.LONG} · WAIT ${cnt.by_action.WAIT}` : "журнал недоступен"),
      kpi("Демосчёт", isBad(m) ? "—" : usd((m.ledger || {}).cash_usd), isBad(m) ? "" : "реализовано " + sign((m.ledger || {}).realized_pnl_usd) + " $")),
    errs.length ? note("Ошибки источника: " + errs.map(([k, v]) => `${k}: ${v}`).join("; "), "bad") : "",
    card([`График ${SYM} · ${TF_LABEL[TF]}`, tag(d.tradable ? "ok" : "wait", d.tradable ? "анализ и демо" : "только анализ")], chartBox,
      note(`${d.source}. Обновлено ${ts(d.fetched_at_ms)}. TradingView Lightweight Charts™ (Apache-2.0), библиотека с нашего сервера.`)),
    decisionCard(dec, d),
    card("Таймфреймы (последняя закрытая свеча)", tfTable(d.context || {}),
        d.d1_rules ? el("div", {}, el("h4", {}, "D1-правила Crypto Shadow (предрегистрация)"),
          table([["правило", (r) => r.title], ["состояние", (r) => r.text], ["проверка", (r) => r.validation]], d.d1_rules, "нет правил")) : "",
        note("Тренд: цена и EMA20 относительно EMA50 и наклон EMA50. Структура: два последних свинга. Уровни — свинги (5M/15M ±3 свечи, старшие ±5).")),
    card("История решений", hist), demoCard(m), replayCard(m));
  const LC = await lib();
  if (!d.rows || !d.rows.length) { chartBox.replaceWith(empty("свечей нет")); return; }
  if (!LC) { chartBox.replaceWith(empty("Библиотека графиков не загрузилась (раздел /owner/vendor выключен на этом сервере).")); return; }
  drawChart(LC, chartBox, d);
  return () => { CHARTS.forEach((x) => x.remove()); CHARTS = []; };
}
