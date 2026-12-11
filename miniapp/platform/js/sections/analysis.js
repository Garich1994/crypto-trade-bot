// Chart Analysis — анализ графиков владельца: монета и любой таймфрейм, график закрытых свечей Gemini, самостоятельный
// анализ выбранного таймфрейма (структура, тренд, уровни, паттерны, сценарии LONG/SHORT, отмена, цели, качество данных),
// отдельно — решение демоисполнения правила mtf15_pullback v1 (15M), журналы, демоконтур с выключателем и replay.
// Данные — личный режим владельца (Source Policy: Gemini private_only); реальных заявок нет.
import { el, card, num, usd, ts, table, unavailable, isBad, load, post, busy, toast, invalidate, empty, kpi, kpis, note, rows, row } from "../core.js";

let SYM = "BTCUSD";
let TF = "15m";
let CHARTS = [];
let LWC = null;
const TF_LABEL = { "5m": "5M", "15m": "15M", "1h": "1H", "4h": "4H", "1d": "1D" };
const ST_CLS = { "LONG SETUP": "ok", "SHORT SETUP": "bad", WAIT: "wait", "NO DATA": "wait", "BLOCKED BY RISK": "wait", "BLOCKED BY COSTS": "wait" };
const ST_TEXT = { "LONG SETUP": "сценарий роста сформирован", "SHORT SETUP": "сценарий снижения сформирован (только аналитика)",
  WAIT: "условий нет — ждать", "NO DATA": "данных недостаточно", "BLOCKED BY RISK": "сценарий есть, но риск вне лимитов",
  "BLOCKED BY COSTS": "сценарий есть, но издержки съедают преимущество" };
const EXEC_TEXT = { opened: "открыта демопозиция", rejected: "отклонено проверкой", cancelled: "отменено (цена ушла)", expired: "срок истёк",
  analysis_only: "только анализ", no_market: "нет потока котировок", interrupted: "прервано", auto_off: "автоисполнение выключено", executing: "исполняется" };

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
const stChip = (s) => tag(ST_CLS[s] || "wait", s || "—");
const sign = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + num(x, 2));
const px = (x) => (x == null ? "—" : num(x, 6));
const dirText = (d) => (d === "long" ? "рост (LONG)" : "снижение (SHORT)");
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));
const ul = (items) => el("ul", {}, ...items.map((t) => el("li", {}, t)));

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
  const a = d.analysis || {};
  const lv = a.levels || {};
  (lv.supports || []).forEach((p, i) => pl(p, up, "S" + (i + 1), 3));
  (lv.resistances || []).forEach((p, i) => pl(p, dn, "R" + (i + 1), 3));
  const sc = (a.scenarios || []).find((s) => s.status === "LONG SETUP" || s.status === "SHORT SETUP");
  if (sc) { pl(sc.entry, css("--ac"), `${TF_LABEL[d.tf]} вход`, 0); pl(sc.invalidation, dn, "отмена", 0); pl((sc.targets || [])[0], up, "цель", 0); }
  const dec = d.decision;
  if (d.tf === "15m" && dec && dec.action === "LONG") { pl(dec.entry, css("--ac"), "v1 вход", 1); pl(dec.stop, dn, "v1 стоп", 1); pl(dec.take, up, "v1 цель", 1); }
  const head = `${d.symbol} · ${TF_LABEL[d.tf]} · ${d.source}`;
  const base = () => legend.replaceChildren(el("b", {}, head), el("br"), `закрытые свечи: ${rws.length} · EMA 20 / 50 / 200 · S/R — уровни ${TF_LABEL[d.tf]}`);
  base();
  ch.subscribeCrosshairMove((p) => {
    const c = p && p.time ? p.seriesData.get(candles) : null;
    if (!c) return base();
    legend.replaceChildren(el("b", {}, head), el("br"), `${ts(p.time)} · O ${num(c.open, 4)} H ${num(c.high, 4)} L ${num(c.low, 4)} C ${num(c.close, 4)}`);
  });
  ch.timeScale().fitContent();
  CHARTS.push(ch);
}

function tfAnalysisCard(a, tf) {
  const title = `Анализ ${SYM.replace("USD", "")} · ${TF_LABEL[tf]} (самостоятельный)`;
  if (!a) return card(title, empty("анализ недоступен"));
  const q = a.quality || {};
  const qline = `${q.status === "ok" ? "в порядке" : q.status === "warn" ? "с замечаниями" : "недостаточно"}: ${(q.notes || []).join("; ")}`;
  if (a.status === "NO DATA") {
    return card([title, stChip("NO DATA")], note("Анализ этого таймфрейма не строится: " + (a.reasons || []).join("; "), "warn"),
      rows(row("Качество данных", qline), row("Время анализа", ts(a.analyzed_at_ms)), row("Источник", a.source)));
  }
  const lv = a.levels || {};
  const lvl = (xs, p) => (xs && xs.length ? xs.map((x, i) => `${p}${i + 1} ${px(x)}`).join(" · ") : "—");
  const scen = table([["сценарий", (s) => dirText(s.direction)], ["статус", (s) => stChip(s.status)],
    ["условие", (s) => s.trigger || "—"], ["вход", (s) => px(s.entry), 1], ["отмена (уровень)", (s) => px(s.invalidation), 1],
    ["цели", (s) => (s.targets && s.targets.length ? s.targets.map(px).join(" · ") : "—")],
    ["R:R до / после изд.", (s) => (s.rr == null ? "—" : `${num(s.rr, 2)} / ${num(s.rr_net, 2)}`)], ["пояснение", (s) => s.why || "—"]],
    a.scenarios || [], "сценариев нет");
  const strat = table([["стратегия", (r) => `${r.title} ${r.version}`], ["направление", (r) => dirText(r.direction)], ["статус", (r) => stChip(r.status)],
    ["вход · стоп · цель", (r) => (r.entry == null ? "—" : `${px(r.entry)} · ${px(r.stop)} · ${px(r.take)}`)], ["почему", (r) => r.why || "—"]],
    a.strategies || [], "нет стратегий");
  const c = a.costs || {};
  return card([title, stChip(a.status)],
    kpis(kpi("Статус " + TF_LABEL[tf], a.status, ST_TEXT[a.status] || "", ST_CLS[a.status] === "ok" ? "ok" : "warn"),
      kpi("Направление рынка", (a.direction || {}).text || "—", "аналитика, не разрешение на сделку"),
      kpi("Цена закрытия", px(a.price), `ATR ${num(a.atr_pct, 2)}% · RSI ${num(a.rsi, 1)}`),
      kpi("Качество данных", q.status === "ok" ? "в порядке" : q.status === "warn" ? "замечания" : "плохое", `${q.bars ?? "—"} свечей · последняя ${q.age_min ?? "—"} мин назад`)),
    rows(row("Рыночная структура", a.structure || "—"), row("Тренд (EMA 20/50/200)", a.trend || "—"),
      row("Поддержки", lvl(lv.supports, "S")), row("Сопротивления", lvl(lv.resistances, "R")),
      row("Подтверждённые паттерны", a.patterns && a.patterns.length ? a.patterns.map((p) => p.name).join(", ") + ` (закрытием свечи ${ts(a.patterns[0].confirmed_at_ms)})` : "нет на последней закрытой свече"),
      row("MACD · объём", `${a.macd || "—"} · ${a.volume || "—"}`),
      row("Время анализа", `${ts(a.analyzed_at_ms)} · последняя закрытая свеча ${TF_LABEL[tf]} ${ts(a.last_close_ms)}`),
      row("Качество данных", qline),
      row("Издержки круга", c.round_trip != null ? `${num(c.round_trip * 100, 2)}% — ${c.source}` : "—"),
      row("Исполнение", (a.execution || {}).text || "—")),
    el("h4", {}, "Потенциальные сценарии"), scen,
    el("h4", {}, "Стратегии на этом таймфрейме"), strat,
    note((a.validation || "") + ". " + ((a.execution || {}).short || ""), "warn"));
}

function decisionCard(dec, d) {
  const title = "Решение демоисполнения · правило mtf15_pullback v1 · 15M";
  if (!dec) return card(title, empty("решений ещё не было — нажмите «Анализировать сейчас»"), note(d.decision_scope || ""));
  const b = dec.body || {};
  const checks = (b.checks || []).map((c) => el("li", {}, (c.ok ? "✓ " : "✗ ") + c.step + ": " + c.text));
  const ex = dec.exec_status ? tag(dec.exec_status === "opened" ? "ok" : "wait", EXEC_TEXT[dec.exec_status] || dec.exec_status) : "—";
  const valid = dec.valid_until_ms ? `${ts(dec.valid_until_ms)}${Date.now() > dec.valid_until_ms ? " (истёк)" : ""}` : "—";
  return card([title, stChip(dec.status)],
    note(d.decision_scope || ""),
    rows(row("Монета · таймфрейм", `${dec.symbol} · 15M (контекст 1H/4H/1D, уточнение 5M)`),
      row("Сформировано", `${ts(dec.created_at_ms)} · свеча 15M закрыта ${ts(dec.bar_close_ms)} · ${dec.trigger === "auto" ? "автоанализ" : "вручную"}`),
      row("Действует до", valid + " — после этого не исполняется"),
      row("Источник данных", (b.data && b.data.source) || "Gemini"),
      row("Статус", `${dec.status} — ${ST_TEXT[dec.status] || ""}`),
      row("Зона входа", b.entry_zone ? `${px(b.entry_zone[0])} … ${px(b.entry_zone[1])}` : "—"),
      row("Stop Loss", px(dec.stop)), row("Take Profit", px(dec.take)),
      row("R:R до / после издержек", dec.rr_gross == null ? "—" : `${num(dec.rr_gross, 2)} / ${num(dec.rr_net, 2)}`),
      row("Издержки круга", b.costs ? `${num(b.costs.round_trip * 100, 2)}% — ${b.costs.source}` : "—"),
      row("Правило · версия", `${dec.strategy} · ${dec.version}`),
      row("Статус проверки правила", (b.validation && b.validation.text) || "—"),
      row("Демоисполнение", el("span", {}, ex, " ", dec.exec_detail || (dec.tradable ? "" : "только анализ (демоисполнение — BTC, ETH, SOL)")))),
    el("h4", {}, "Причина решения"), ul(b.reasons || []),
    b.cancel && b.cancel.length ? el("div", {}, el("h4", {}, "Условия отмены"), ul(b.cancel)) : "",
    el("h4", {}, "Проверки (по порядку)"), el("ul", { class: "checks" }, ...checks));
}

function switchButton(ax) {
  if (!ax) return "";
  if (ax.locked) return tag("wait", "автоисполнение выключено на сервере");
  return el("button", { class: "sm", onclick: (e) => busy(e.currentTarget, async () => {
    try { const j = await post("/api/owner/analysis/auto-exec", { enabled: !ax.enabled }); toast("Автоисполнение " + (j.auto_exec.enabled ? "включено" : "выключено") + "; анализ продолжается", "ok"); invalidate("/api/owner/analysis"); rerender(); }
    catch (err) { toast("Не переключено: " + err.message, "bad"); } }) }, ax.enabled ? "Выключить автоисполнение" : "Включить автоисполнение");
}

function demoCard(m) {
  if (isBad(m)) return card("Демоторговля", unavailable(m));
  const L = m.ledger || {}, ax = m.auto_exec || {};
  const open = table([["монета", (r) => r.symbol], ["вход", (r) => px(r.entry_price), 1], ["стоп", (r) => px(r.stop_price), 1],
    ["цель", (r) => px(r.take_price), 1], ["объём $", (r) => usd(r.cost_usd), 1], ["комиссия $", (r) => usd(r.entry_fee), 1],
    ["открыта", (r) => ts(r.opened_at * 1000)], ["решение", (r) => r.reason || "—"]], L.open_positions || [], "открытых позиций нет");
  const closed = table([["монета", (r) => r.symbol], ["вход", (r) => px(r.entry_price), 1], ["выход", (r) => px(r.exit_price), 1],
    ["P&L $", (r) => sign(r.pnl_usd), 1], ["комиссии $", (r) => (r.entry_fee == null || r.exit_fee == null ? "—" : usd(r.entry_fee + r.exit_fee)), 1],
    ["закрыта", (r) => ts(r.closed_at * 1000)], ["причина", (r) => r.close_reason || r.reason || "—"]], L.closed_recent || [], "закрытых сделок пока нет");
  const eq = (m.equity || []).slice(-30).reverse();
  return card(["Демоторговля (live forward, контур signals)", tag(ax.enabled ? "ok" : "wait", ax.enabled ? "автоисполнение включено" : "автоисполнение выключено"), switchButton(ax)],
    kpis(kpi("Деньги счёта", usd(L.cash_usd), "капитал " + usd(L.capital_usd)), kpi("Реализованный P&L", sign(L.realized_pnl_usd) + " $", "сегодня " + sign(L.today_realized_usd) + " $"),
      kpi("Комиссии", usd(L.fees_paid_usd), "модель: " + ((L.fee_model && L.fee_model.source) || "Gemini")),
      kpi("Открыто / закрыто", `${(L.open_positions || []).length} / ${(L.closed_recent || []).length}`, "лимиты владельца: позиция ≤ $" + ((L.limits || {}).max_position_usd || "—") + ", ≤ " + ((L.limits || {}).max_open || "—") + " позиций")),
    note("Выключатель останавливает только новые демооткрытия. Анализ, журнал решений и закрытие открытых позиций по стопу и цели продолжаются. " + (ax.text || "")),
    el("h4", {}, "Открытые позиции"), open, el("h4", {}, "Закрытые сделки"), closed,
    el("h4", {}, "История баланса"), table([["время", (r) => ts(r.t * 1000)], ["монета", (r) => r.symbol], ["P&L $", (r) => sign(r.pnl_usd), 1], ["баланс $", (r) => usd(r.equity_usd), 1]], eq, "закрытых сделок нет — баланс не менялся"),
    note(m.note || ""));
}

function setupsCard(j) {
  if (isBad(j)) return card("Журналы стратегий (live forward)", unavailable(j));
  const stats = table([["стратегия", (r) => `${r.strategy} ${r.version}`], ["направление", (r) => dirText(r.direction)], ["сценариев", (r) => r.n, 1],
    ["ждут исхода", (r) => r.pending, 1], ["закрыто", (r) => r.closed, 1], ["цель / стоп", (r) => `${r.targets} / ${r.stops}`, 1],
    ["сумма R до изд.", (r) => num(r.r_gross, 2), 1], ["сумма R после", (r) => num(r.r_net, 2), 1]], j.setup_stats || [], "сценариев пока не было");
  const last = table([["свеча", (r) => ts(r.bar_close_ms)], ["монета · ТФ", (r) => `${r.symbol.replace("USD", "")} · ${TF_LABEL[r.tf]}`], ["стратегия", (r) => r.strategy],
    ["направление", (r) => dirText(r.direction)], ["статус", (r) => stChip(r.status)], ["вход · стоп · цель", (r) => `${px(r.entry)} · ${px(r.stop)} · ${px(r.take)}`],
    ["исход", (r) => r.outcome], ["R до / после", (r) => (r.r_gross == null ? "—" : `${num(r.r_gross, 2)} / ${num(r.r_net, 2)}`), 1]], (j.setups || []).slice(0, 40), "сценариев пока не было");
  return card("Журналы стратегий (live forward)", note(j.setups_note || ""), stats, el("h4", {}, "Последние сценарии"), last);
}

const VERDICT = {
  "нет устойчивого преимущества до издержек": "нет преимущества",
  "до издержек плюс, после базовых издержек Gemini — минус": "минус после издержек",
  "плюс только на test — неустойчиво": "неустойчиво",
  "недостаточно сделок": "мало сделок",
  "плюс после базовых издержек на test (не доказательство; нужна проверка вперёд)": "плюс после издержек (нужна проверка вперёд)",
};

function researchCard(r) {
  if (isBad(r)) return card("Стратегии и историческая проверка", unavailable(r));
  const defs = Object.entries(r.strategies || {}).map(([k, v]) => el("div", {}, el("h4", {}, `${v.title} · ${k} ${v.version}`), el("p", {}, v.text),
    el("p", {}, "LONG: " + v.long.join("; ")), el("p", {}, "SHORT: " + v.short.join("; ")), el("p", {}, "Уровни: " + v.levels)));
  const res = r.research;
  if (!res || !res.results || !res.results.table) return card("Стратегии и историческая проверка", note((r.validation || "") + ". " + (r.note || ""), "warn"),
    empty("историческая проверка ещё не сохранялась"), el("details", {}, el("summary", {}, "Точные правила"), ...defs));
  const all = res.results.table;
  const pct = (x) => (x == null ? "—" : num(x * 100, 1));
  const net = (x, id) => ((x.net || {})[id] ? num(x.net[id].avg_r_net, 2) : "—");
  const cols = [["источник", (x) => (x.source === "binance_archive" ? "архив Binance" : "Gemini")], ["ТФ", (x) => TF_LABEL[x.tf] || x.tf],
    ["стратегия", (x) => x.strategy], ["сторона", (x) => (x.direction === "long" ? "LONG" : "SHORT")], ["выборка", (x) => x.split], ["сделок", (x) => x.n, 1],
    ["цель раньше стопа %", (x) => pct(x.hit_rate), 1], ["направление верно % (база)", (x) => `${pct(x.dir_acc)} (${pct(x.base_dir_rate_test)})`, 1],
    ["R до издержек", (x) => num(x.avg_r_gross, 3), 1], ["t", (x) => num(x.t_gross, 1), 1],
    ["R после: Gemini база", (x) => net(x, "gemini_base_taker"), 1], ["maker (гипот.)", (x) => net(x, "gemini_base_maker"), 1],
    ["$1M (гипот.)", (x) => net(x, "gemini_1m_taker"), 1], ["вывод", (x) => VERDICT[x.verdict] || x.verdict]];
  const main = all.filter((x) => x.source === "binance_archive" && x.split === "test" && x.strategy !== "baseline_ema_cross");
  const plus = main.filter((x) => (x.verdict || "").startsWith("плюс после")).length;
  return card("Стратегии и историческая проверка", note((r.validation || "") + ". " + (r.note || ""), "warn"),
    note(`${ts(res.created_at_ms)} · ${(res.params || {}).note || ""}`),
    kpis(kpi("Проверено", "3 стратегии × 2 стороны", "плюс базовое правило EMA20/50 для сравнения"),
      kpi("Устойчивый плюс после издержек (test)", `${plus} из ${main.length}`, "архив Binance 2019–2026, 15M/1H/4H/1D", plus ? "ok" : "warn"),
      kpi("Демоисполнение", "только v1 (15M)", "новые стратегии — аналитика, к демосчёту не допущены")),
    el("h4", {}, "Проверочная выборка (test), архив Binance: R — результат сделки в долях риска"),
    table(cols.filter(([h]) => !["источник", "выборка"].includes(h)), main, "нет результатов"),
    el("details", {}, el("summary", {}, "Базовое правило и обучающая выборка (train)"),
      table(cols, all.filter((x) => !main.includes(x)), "нет результатов")),
    el("details", {}, el("summary", {}, "Точные правила"), ...defs));
}

function replayCard(m) {
  const r = m && m.replay;
  const btn = el("button", { class: "sm", onclick: (e) => busy(e.currentTarget, async () => {
    try { const j = await post("/api/owner/analysis/replay", { symbols: ["BTCUSD", "ETHUSD", "SOLUSD"] }); toast(`Replay: решений ${j.summary.decisions}, LONG ${j.summary.long_decisions}`, "ok"); invalidate("/api/owner/analysis"); rerender(); }
    catch (err) { toast("Replay не выполнен: " + err.message, "bad"); } }) }, "Запустить replay");
  if (!r) return card(["Исторический replay правила v1 (не live)", btn], empty("replay ещё не запускался"));
  const s = r.summary || {};
  const per = Object.entries(s.per_symbol || {}).map(([k, v]) => ({ k, ...v }));
  return card(["Исторический replay правила v1 (не live)", btn],
    note("ИСТОРИЧЕСКИЙ REPLAY — прогон правила v1 по закрытым свечам Gemini; не является торговлей на живом рынке и не смешивается с демоконтуром. Спред — предположение.", "warn"),
    kpis(kpi("Решений", s.decisions), kpi("LONG", s.long_decisions), kpi("Сделок закрыто", s.trades_closed, `плюс ${s.wins ?? "—"} · минус ${s.losses ?? "—"}`),
      kpi("Итог $ до / после комиссий", `${sign(s.gross_pnl_usd)} / ${sign(s.net_pnl_usd)}`, "вывод: " + (s.verdict || "—"))),
    table([["монета", (x) => x.k], ["решений", (x) => x.decisions, 1], ["LONG", (x) => x.long, 1],
      ["что блокировало", (x) => Object.entries(x.blocked_by || {}).sort((a, b) => b[1] - a[1]).map(([k, n]) => `${k}: ${n}`).join(", ") || "—"],
      ["период", (x) => (x.period ? ts(x.period[0]) + " — " + ts(x.period[1]) : "—")]], per, "нет данных"),
    table([["монета", (t) => t.symbol], ["вход", (t) => ts(t.entry_ms)], ["цена", (t) => px(t.entry), 1], ["выход", (t) => t.exit_reason || t.status],
      ["P&L $", (t) => sign(t.pnl_usd), 1], ["R после издержек", (t) => num(t.net_r, 2), 1]], (r.trades || []).slice().reverse(), "сделок в replay нет"),
    note(`${ts(r.created_at_ms)} · ${s.note || ""}`));
}

function tfTable(ctx) {
  const list = ["5m", "15m", "1h", "4h", "1d"].map((t) => ({ t, ...(ctx[t] || {}) }));
  const dir = (x) => (x.trend_dir === 1 ? tag("ok", "вверх") : x.trend_dir === -1 ? tag("bad", "вниз") : tag("wait", "смешанный"));
  return table([
    ["ТФ", (x) => TF_LABEL[x.t]], ["тренд", (x) => (x.status === "ok" ? dir(x) : tag("wait", x.status))],
    ["EMA", (x) => x.trend || x.reason || "—"], ["структура", (x) => x.structure || "—"],
    ["RSI", (x) => num(x.rsi, 1), 1], ["MACD, гист.", (x) => num(x.macd && x.macd.hist, 4), 1],
    ["ATR %", (x) => num(x.atr_pct, 2), 1], ["волатильность", (x) => x.volatility || "—"], ["объём", (x) => x.volume || "—"],
    ["поддержка", (x) => num(x.support, 4), 1], ["сопротивление", (x) => num(x.resistance, 4), 1],
    ["паттерны", (x) => (x.patterns && x.patterns.length ? x.patterns.join(", ") : "—")], ["свечей", (x) => x.bars, 1],
    ["закрытие", (x) => (x.last_close_ms ? ts(x.last_close_ms) : "—")]], list, "нет данных");
}

export async function render(box, { force, header }) {
  CHARTS.forEach((c) => c.remove()); CHARTS = [];
  const seg = (vals, cur, label, set) => el("div", { class: "seg", role: "group", "aria-label": label }, ...vals.map(([v, t]) =>
    el("button", { class: v === cur ? "active" : "", onclick: () => { set(v); rerender(); } }, t)));
  const runBtn = el("button", { class: "primary", onclick: (e) => busy(e.currentTarget, async () => {
    try { const j = await post("/api/owner/analysis/run", { symbol: SYM }); toast(`${SYM}: решение v1 (15M) — ${j.decision.status}${j.decision.already_recorded ? " (эта свеча уже была проанализирована)" : ""}`, j.decision.action === "LONG" ? "ok" : "warn"); invalidate("/api/owner/analysis"); rerender(); }
    catch (err) { toast("Анализ не выполнен: " + err.message, "bad"); } }) }, "Анализировать сейчас");
  header.prepend(seg([["BTCUSD", "BTC"], ["ETHUSD", "ETH"], ["SOLUSD", "SOL"], ["XRPUSD", "XRP"], ["DOGEUSD", "DOGE"]], SYM, "Монета", (v) => { SYM = v; }),
    seg(Object.entries(TF_LABEL), TF, "Таймфрейм", (v) => { TF = v; }), runBtn);
  let d, m, j, r;
  try { d = await load(`/api/owner/analysis?symbol=${SYM}&tf=${TF}`, 30000, force); } catch (e) { d = { status: "unavailable", reason: e.message }; }
  if (isBad(d)) { box.replaceChildren(card("Анализ графиков", unavailable(d))); return; }
  try { m = await load("/api/owner/analysis/demo", 30000, force); } catch (e) { m = { status: "unavailable", reason: e.message }; }
  try { j = await load("/api/owner/analysis/journal?limit=60", 30000, force); } catch (e) { j = { status: "unavailable", reason: e.message }; }
  try { r = await load("/api/owner/analysis/research", 300000, force); } catch (e) { r = { status: "unavailable", reason: e.message }; }
  const dec = d.decision, a = d.analysis || {};
  const chartBox = el("div", { class: "charts" });
  const hist = isBad(j) ? unavailable(j) : table([["свеча 15M", (x) => ts(x.bar_close_ms)], ["монета", (x) => x.symbol], ["статус", (x) => stChip(x.status)],
    ["вход", (x) => px(x.entry), 1], ["стоп", (x) => px(x.stop), 1], ["цель", (x) => px(x.take), 1], ["R:R после изд.", (x) => num(x.rr_net, 2), 1],
    ["исполнение", (x) => EXEC_TEXT[x.exec_status] || x.exec_status || "—"], ["запуск", (x) => (x.trigger === "auto" ? "авто" : x.trigger)], ["причина", (x) => (x.reasons || [])[0] || "—"]],
    j.history, "решений пока нет");
  const cnt = !isBad(j) && j.counts ? j.counts : null;
  const errs = Object.entries(d.errors || {});
  const ax = d.auto_exec || {};
  box.replaceChildren(
    kpis(kpi(`Анализ ${TF_LABEL[TF]}`, a.status || "—", ST_TEXT[a.status] || "", ST_CLS[a.status] === "ok" ? "ok" : "warn"),
      kpi("Направление " + TF_LABEL[TF], (a.direction || {}).text || "—", d.quote ? `цена ${num(d.quote.last, 6)} · спред ${num(d.spread_bps, 1)} б.п.` : ""),
      kpi("Решение v1 · 15M", dec ? dec.status : "—", dec ? "свеча " + ts(dec.bar_close_ms) : "анализа ещё не было", dec && dec.action === "LONG" ? "ok" : "warn"),
      kpi("Решений в журнале", cnt ? cnt.total : "—", cnt ? Object.entries(cnt.by_status || {}).map(([k, n]) => `${k} ${n}`).join(" · ") : "журнал недоступен"),
      kpi("Демосчёт", isBad(m) ? "—" : usd((m.ledger || {}).cash_usd), ax.enabled ? "автоисполнение включено" : "автоисполнение выключено")),
    errs.length ? note("Ошибки источника: " + errs.map(([k, v]) => `${k}: ${v}`).join("; "), "bad") : "",
    card([`График ${SYM} · ${TF_LABEL[TF]}`, tag(d.tradable ? "ok" : "wait", d.tradable ? "анализ и демо" : "только анализ")], chartBox,
      note(`${d.source}. Обновлено ${ts(d.fetched_at_ms)}. Линии S/R и сценарий — анализ ${TF_LABEL[TF]}${TF === "15m" ? "; v1 — решение демоисполнения" : ""}. TradingView Lightweight Charts™ (Apache-2.0), библиотека с нашего сервера.`)),
    tfAnalysisCard(a, TF),
    decisionCard(dec, d),
    card("Все таймфреймы (последняя закрытая свеча)", tfTable(d.context || {}),
        d.d1_rules ? el("div", {}, el("h4", {}, "D1-правила Crypto Shadow (предрегистрация)"),
          table([["правило", (x) => x.title], ["состояние", (x) => x.text], ["проверка", (x) => x.validation]], d.d1_rules, "нет правил")) : "",
        note("Тренд: цена и EMA20 относительно EMA50 и наклон EMA50. Структура: два последних свинга. Уровни — свинги (5M/15M ±3 свечи, старшие ±5).")),
    card("История решений v1 (15M)", hist), demoCard(m), setupsCard(j), researchCard(r), replayCard(m));
  const LC = await lib();
  if (!d.rows || !d.rows.length) { chartBox.replaceWith(empty("свечей нет")); return; }
  if (!LC) { chartBox.replaceWith(empty("Библиотека графиков не загрузилась (раздел /owner/vendor выключен на этом сервере).")); return; }
  drawChart(LC, chartBox, d);
  return () => { CHARTS.forEach((x) => x.remove()); CHARTS = []; };
}
