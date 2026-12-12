// Trading Terminal — графики из личного хранилища владельца (только закрытые свечи, /api/owner/intel), котировки
// потока (если сервер его запустил), отчёты рыночного отдела и торговой команды. Professional Terminal 3D-команды —
// отдельной кнопкой. Библиотека графиков — TradingView Lightweight Charts, закреплённая версия с нашего сервера.
import { el, card, chip, num, ts, table, unavailable, isBad, load, txt, launch, HQ_URL, empty, kpi, kpis } from "../core.js";

let TF = "1h";
let CHARTS = [];
let LWC = null;
// Масштаб задаём, когда у контейнера есть ширина (см. market.js): иначе свечи сжимаются к правому краю.
function whenSized(box, fn) {
  const run = () => { try { fn(); } catch { /* график уже удалён */ } };
  if (box.clientWidth > 0) return requestAnimationFrame(run);
  const ro = new ResizeObserver(() => { if (box.clientWidth > 0) { ro.disconnect(); requestAnimationFrame(run); } });
  ro.observe(box);
}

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
function ema(rows, n) {
  const k = 2 / (n + 1), out = []; let e = null;
  rows.forEach((r, i) => { e = e == null ? r[4] : r[4] * k + e * (1 - k); if (i >= n - 1) out.push({ time: r[0] / 1000, value: e }); });
  return out;
}
function chart(LC, box, sym, rows, c) {
  const wrap = el("div", { class: "lwc" }), legend = el("div", { class: "legend" });
  wrap.append(legend); box.append(wrap);
  const up = css("--ok"), dn = css("--bad"), line = css("--line"), tx = css("--tx2"), bg = css("--s1");
  const ch = LC.createChart(wrap, { autoSize: true,
    layout: { background: { type: "solid", color: bg }, textColor: tx, attributionLogo: true, fontFamily: css("--font") },
    grid: { vertLines: { color: line }, horzLines: { color: line } }, crosshair: { mode: LC.CrosshairMode.Normal },
    rightPriceScale: { borderColor: line }, timeScale: { borderColor: line, timeVisible: c.tf !== "1d", secondsVisible: false },
    localization: { locale: "ru-RU", timeFormatter: (t) => new Date(t * 1000).toISOString().replace("T", " ").slice(0, 16) + "Z" } });
  const candles = ch.addSeries(LC.CandlestickSeries, { upColor: up, downColor: dn, borderVisible: false, wickUpColor: up, wickDownColor: dn });
  candles.setData(rows.map((r) => ({ time: r[0] / 1000, open: r[1], high: r[2], low: r[3], close: r[4] })));
  const vol = ch.addSeries(LC.HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
  ch.priceScale("vol").applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
  vol.setData(rows.map((r) => ({ time: r[0] / 1000, value: r[5], color: (r[4] >= r[1] ? up : dn) + "66" })));
  const e20 = ch.addSeries(LC.LineSeries, { color: css("--warn"), lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
  const e50 = ch.addSeries(LC.LineSeries, { color: css("--ac"), lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
  e20.setData(ema(rows, 20)); e50.setData(ema(rows, 50));
  const head = `${sym} · ${c.tf} · ${c.source}`;
  const base = () => legend.replaceChildren(el("b", {}, head), el("br"), `закрытые свечи до ${ts(c.last_closed_ms)} · ${rows.length} шт · EMA 20 / EMA 50`);
  base();
  ch.subscribeCrosshairMove((p) => {
    const d = p && p.time ? p.seriesData.get(candles) : null;
    if (!d) return base();
    const v = p.seriesData.get(vol), a = p.seriesData.get(e20), b = p.seriesData.get(e50);
    legend.replaceChildren(el("b", {}, head), el("br"), `${ts(p.time)} · O ${num(d.open, 4)} H ${num(d.high, 4)} L ${num(d.low, 4)} C ${num(d.close, 4)}`,
      el("br"), `объём ${num(v && v.value, 4)} · EMA20 ${num(a && a.value, 2)} · EMA50 ${num(b && b.value, 2)}`);
  });
  whenSized(wrap, () => ch.timeScale().fitContent());
  CHARTS.push(ch);
}

export async function render(box, { force, header }) {
  CHARTS.forEach((c) => c.remove()); CHARTS = [];
  const seg = el("div", { class: "seg", role: "group", "aria-label": "Таймфрейм" }, ...["1h", "4h", "1d"].map((t) =>
    el("button", { class: t === TF ? "active" : "", onclick: () => { TF = t; window.dispatchEvent(new HashChangeEvent("hashchange")); } }, t)));
  header.prepend(seg, el("a", { class: "btn", href: HQ_URL("terminal") }, "Professional Terminal"));
  let d;
  try { d = await load("/api/owner/intel?tf=" + TF, 20000, force); } catch (e) { d = { status: "unavailable", reason: e.message }; }
  if (isBad(d)) { box.replaceChildren(card("Терминал", unavailable(d))); return; }
  const c = d.charts, q = d.quotes;
  const chartsBox = el("div", { class: "charts" });
  const chartNote = el("div", { class: "note" });
  const quotes = isBad(q) ? unavailable(q) : table([["инструмент", (r) => r.s], ["bid", (r) => (r.status ? chip(r.status) : num(r.bid, 4)), 1],
    ["ask", (r) => num(r.ask, 4), 1], ["середина", (r) => num(r.price, 4), 1], ["возраст, с", (r) => num(r.age_sec, 1), 1]],
    Object.entries(q.quotes || {}).map(([s, v]) => ({ s, ...v })), "котировок нет");
  const mr = d.market_report, tr = d.trading_report;
  box.replaceChildren(
    kpis(kpi("Источник графиков", isBad(c) ? "нет данных" : c.source || "—", isBad(c) ? (c && c.reason) || "" : "личное хранилище, только закрытые свечи"),
      kpi("Последняя закрытая свеча", isBad(c) ? "—" : ts(c.last_closed_ms), "таймфрейм " + TF),
      kpi("Поток котировок", isBad(q) ? "не запущен" : "работает", isBad(q) ? (q && q.reason) || "" : "Gemini WebSocket, личный режим", isBad(q) ? "warn" : "ok"),
      kpi("Сборщик 24/7", d.collector && d.collector.status ? chip(d.collector.status) : "—", d.collector && d.collector.last_success ? "успешный проход " + ts(d.collector.last_success) : "")),
    card(["Графики", chartNote], chartsBox,
      el("div", { class: "note mt" }, "TradingView Lightweight Charts™ v5.3.0 — © 2025 TradingView, Inc., лицензия Apache-2.0 (",
        el("a", { href: "/owner/vendor/lightweight-charts.LICENSE" }, "LICENSE"), ", ", el("a", { href: "/owner/vendor/lightweight-charts.NOTICE" }, "NOTICE"),
        "). Библиотека отдаётся с нашего сервера; данные графиков сторонним сервисам не передаются.")),
    el("div", { class: "g g2" },
      card("Котировки (личный режим владельца)", quotes, el("div", { class: "note mt" }, "Данные Gemini — только для личного использования владельца; в 3D и сторонним AI не передаются.")),
      card(["Отчёт рыночного отдела", el("button", { class: "sm", onclick: () => launch("market_review", "Обзор рынка") }, "Запустить обзор")],
        mr ? (isBad(mr) ? unavailable(mr) : el("div", {}, el("div", { class: "note" }, `${ts(mr.finished_ms)} · проверка: ${mr.verdict || "—"}`), txt(mr.text))) : empty("обзоров рынка ещё не было"))),
    card(["Отчёт торговой команды", el("button", { class: "sm", onclick: () => launch("trading_research", "Исследование торговой команды") }, "Запустить исследование")],
      tr ? (isBad(tr) ? unavailable(tr) : el("div", {}, el("div", { class: "note" }, `${ts(tr.finished_ms)} · исследование ${tr.study_id || "—"} · торговое разрешение: ${tr.trading_permission || "нет"}`), txt(tr.text)))
        : empty("исследований торговой команды ещё не было")),
  );
  if (isBad(c)) { chartsBox.replaceWith(unavailable(c)); return; }
  const skipped = Object.entries(c.partial_buckets_skipped || {}).filter(([, n]) => n).map(([s, n]) => `${s}: ${n}`).join(", ");
  chartNote.textContent = (c.built_from ? `собрано из ${c.built_from} по UTC` : "") + (skipped ? ` · неполные интервалы скрыты (${skipped})` : "");
  const LC = await lib();
  const series = Object.entries(c.series || {});
  if (!series.length) { chartsBox.replaceWith(empty("свечей в хранилище пока нет")); return; }
  if (!LC) { chartsBox.replaceWith(el("div", { class: "m-na" }, "Библиотека графиков не загрузилась (раздел /owner/vendor выключен на этом сервере).")); return; }
  for (const [s, rows] of series) if (rows.length) chart(LC, chartsBox, s, rows, c);
  return () => { CHARTS.forEach((x) => x.remove()); CHARTS = []; };
}
