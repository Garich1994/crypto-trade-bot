// Рынок — простой терминал: монеты площадки (Gemini или Alpaca, личный режим владельца), крупный график выбранной
// монеты и пять строк анализа: тренд, уровни, паттерны, сценарий, издержки. Ручная демопозиция: Gemini — виртуальный
// счёт (реальных заявок нет), Alpaca — заявка на paper-счёте Alpaca (деньги демонстрационные).
import { el, num, usd, ago, load, post, toast, invalidate, busy, empty } from "../core.js";
import { venue, setVenue, vq, venueBar } from "../venue.js";

const SYMS = { gemini: "BTCUSD", alpaca: "BTC/USD" };
let SYM = "BTCUSD";
let TF = "4h";
let Q = "";
let LWC = null;
let CHART = null;
// 5M — только просмотр графика, 15M — ещё и автоторговля виртуальными фьючерсами: Gemini — пять монет анализа, Alpaca — четыре основные
const DETAIL = { gemini: ["BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "DOGEUSD"], alpaca: ["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"] };
const INTRADAY = ["5m", "15m"];
const TFL = { "5m": "5M", "15m": "15M", "1h": "1H", "4h": "4H", "1d": "1D" };
const ST = { "LONG SETUP": ["up", "LONG"], "SHORT SETUP": ["down", "SHORT · только наблюдение"],
  "BLOCKED BY COSTS": ["muted", "не окупает комиссию"], "BLOCKED BY RISK": ["muted", "риск вне правил"],
  WAIT: ["muted", "ждать"], "NO DATA": ["muted", "нет данных"] };
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
// Цены: до 2 знаков у крупных, до 8 значащих у мелких (PEPE 3,65e-06 — полностью), запись без экспоненты.
const px = (x) => (x == null || !Number.isFinite(Number(x)) ? "—"
  : Number(x).toLocaleString("ru-RU", Math.abs(x) >= 100 ? { maximumFractionDigits: 2 } : { maximumSignificantDigits: 8 }));
const chg = (x) => (x == null ? el("span", { class: "muted" }, "—")
  : el("span", { class: x >= 0 ? "up" : "down" }, (x > 0 ? "+" : "") + num(x, 2) + "%"));
const stText = (s) => ST[s] || ["muted", s || "—"];
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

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

// Слои технического анализа на графике: включаются кнопками под графиком, выбор запоминается в браузере.
const LAYERS = [
  ["ema", "EMA 20/50/200", true], ["vwap", "Средняя цена (VWAP)", true], ["zones", "Зоны поддержки/сопротивления", true],
  ["lines", "Трендовые линии", true], ["liq", "Ликвидность", true], ["profile", "Профиль объёма", true],
  ["marks", "Структура и свечные модели", true], ["setups", "Сценарии агентов", true], ["bb", "Bollinger 20/2", false],
  ["rsi", "RSI", true], ["macd", "MACD", false]];
const TA_KEY = "cp.ta.v1";
const VISIBLE = 120;                                    // на экране — последние 120 свечей, история — прокруткой
function taState() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(TA_KEY) || "{}"); } catch { saved = {}; }
  return Object.fromEntries(LAYERS.map(([k, , on]) => [k, typeof saved[k] === "boolean" ? saved[k] : on]));
}
let TA = taState();
let LAST = null;

// Зоны и профиль объёма рисуются прямо на холсте графика (под свечами).
class Bands {
  constructor(zones, profile, col, show) { this.zones = zones; this.profile = profile; this.col = col; this.show = show; this.series = null; }
  attached(p) { this.series = p.series; }
  detached() { this.series = null; }
  updateAllViews() { /* координаты берутся при каждой отрисовке */ }
  paneViews() { return [{ zOrder: () => "bottom", renderer: () => ({ draw: (target) => this.paint(target) }) }]; }
  paint(target) {
    const s = this.series;
    if (!s) return;
    target.useBitmapCoordinateSpace(({ context: ctx, bitmapSize, horizontalPixelRatio: hr, verticalPixelRatio: vr }) => {
      const W = bitmapSize.width, c = this.col;
      if (this.show.zones) {
        for (const z of this.zones) {
          const y1 = s.priceToCoordinate(z.high), y2 = s.priceToCoordinate(z.low);
          if (y1 == null || y2 == null) continue;
          const top = Math.min(y1, y2) * vr, h = Math.max(2 * vr, Math.abs(y2 - y1) * vr);
          ctx.fillStyle = z.kind === "support" ? c.ok : z.kind === "resistance" ? c.bad : c.warn;
          ctx.globalAlpha = 0.12; ctx.fillRect(0, top, W, h);
          ctx.globalAlpha = 0.45; ctx.fillRect(0, top, W, vr); ctx.fillRect(0, top + h - vr, W, vr);
          ctx.globalAlpha = 0.9; ctx.font = `${10 * vr}px ${c.font}`;
          const name = z.kind === "support" ? "поддержка" : z.kind === "resistance" ? "сопротивление" : "цена в зоне";
          ctx.fillText(`${name} ×${z.touches}`, 6 * hr, top + h - 4 * vr);
        }
      }
      const pr = this.profile;
      if (this.show.profile && pr && pr.bins.length) {
        const max = Math.max(...pr.bins.map((b) => b[2]));
        const maxW = W * 0.22;
        for (const [lo, hi, v] of pr.bins) {
          const y1 = s.priceToCoordinate(hi), y2 = s.priceToCoordinate(lo);
          if (y1 == null || y2 == null || !(max > 0)) continue;
          const w = (v / max) * maxW, poc = pr.poc >= lo && pr.poc <= hi, va = lo >= pr.val && hi <= pr.vah;
          ctx.fillStyle = poc ? c.warn : va ? c.ac : c.tx3;
          ctx.globalAlpha = poc ? 0.6 : va ? 0.3 : 0.18;
          ctx.fillRect(W - w, Math.min(y1, y2) * vr, w, Math.max(vr, Math.abs(y2 - y1) * vr - vr));
        }
      }
      ctx.globalAlpha = 1;
    });
  }
}

const pts = (arr) => (arr || []).map(([time, value]) => ({ time, value }));
// Масштаб задаём, когда у контейнера есть ширина: график, созданный на нулевой ширине (скрытая вкладка,
// смена площадки), иначе сжимает свечи к правому краю.
function whenSized(box, fn) {
  const run = () => { try { fn(); } catch { /* график уже удалён */ } };
  if (box.clientWidth > 0) return requestAnimationFrame(run);
  const ro = new ResizeObserver(() => { if (box.clientWidth > 0) { ro.disconnect(); requestAnimationFrame(run); } });
  ro.observe(box);
}

/** Сделка, открытая с экрана фьючерсов: её уровни рисуются на графике этой монеты. Не сохраняется между перезапусками.
 *  Пока включён режим сделки (FOCUS), на графике только свечи, объём и линии сделки — слои анализа временно скрыты,
 *  сохранённый выбор слоёв не меняется. */
let TRADE = null;
let FOCUS = false;
let LEGEND = null;
export function showTrade(t) { TRADE = t ? { ...t, fresh: true } : null; FOCUS = Boolean(t); }

/** Позиция виртуальных фьючерсов → график её монеты (Alpaca) на её ТФ с линиями входа, стопа, цели и ликвидации. */
export function openTrade(p) {
  showTrade({ symbol: p.symbol, side: p.side, status: p.status, tf: p.tf, entry: p.entry_price, stop: p.stop_price,
    take: p.take_price, liq: p.liq_price, limit: p.limit_price, exit: p.exit_price });
  location.hash = "#/market?v=alpaca&s=" + encodeURIComponent(p.symbol);
}

function tradeNote(LC, box) {
  const t = TRADE;
  const btn = el("button", { class: "sm" }, FOCUS ? "Показать индикаторы" : "Только сделка");
  btn.onclick = () => { FOCUS = !FOCUS; if (LEGEND) LEGEND.hidden = FOCUS; if (LAST) draw(LC, box, LAST); };
  return el("div", { class: "note trade-note" }, el("span", {}, "Сделка " + (t.side === "long" ? "LONG" : "SHORT") + " " + t.symbol
    + (t.tf ? " " + t.tf.toUpperCase() : "") + " · линии: вход, стоп, цель, ликвидация (модель)"
    + (FOCUS ? " · индикаторы скрыты" : "")), btn);
}

function draw(LC, box, d) {
  if (CHART) { try { CHART.remove(); } catch { /* уже удалён */ } CHART = null; }
  const mine = Boolean(TRADE && TRADE.symbol === SYM);
  const focus = mine && FOCUS;
  const ta = d.ta && d.ta.ok && !focus ? d.ta : null;
  const wrap = el("div", { class: "lwc" + (TA.rsi && ta ? " with-rsi" : "") + (TA.macd && ta ? " with-macd" : "") });
  box.replaceChildren(wrap);
  if (mine) box.prepend(tradeNote(LC, box));
  const col = { ok: css("--ok"), bad: css("--bad"), ac: css("--ac"), warn: css("--warn"), tx: css("--tx"), tx2: css("--tx2"),
    tx3: css("--tx3"), line: css("--line"), font: css("--font") };
  const ch = LC.createChart(wrap, { autoSize: true,
    layout: { background: { type: "solid", color: css("--s1") }, textColor: col.tx2, attributionLogo: true, fontFamily: col.font, fontSize: 12,
      panes: { separatorColor: col.line } },
    grid: { vertLines: { color: col.line }, horzLines: { color: col.line } }, crosshair: { mode: LC.CrosshairMode.Normal },
    rightPriceScale: { borderColor: col.line }, timeScale: { borderColor: col.line, timeVisible: d.tf !== "1d", secondsVisible: false },
    localization: { locale: "ru-RU", timeFormatter: (t) => new Date(t * 1000).toISOString().replace("T", " ").slice(0, 16) + "Z" } });
  // в режиме сделки шкала включает все её линии (вход, стоп, цель, ликвидация), иначе ликвидация уходит за край графика
  const levels = focus ? [TRADE.entry, TRADE.stop, TRADE.take, TRADE.liq, TRADE.limit].map(Number).filter((x) => Number.isFinite(x) && x > 0) : [];
  const autoscale = levels.length ? { autoscaleInfoProvider: (orig) => {
    const r = orig();
    if (!r || !r.priceRange) return r;
    return { ...r, priceRange: { minValue: Math.min(r.priceRange.minValue, ...levels), maxValue: Math.max(r.priceRange.maxValue, ...levels) } };
  } } : {};
  const c = ch.addSeries(LC.CandlestickSeries, { upColor: col.ok, downColor: col.bad, borderVisible: false, wickUpColor: col.ok, wickDownColor: col.bad, ...autoscale });
  c.setData(d.rows.map((r) => ({ time: r[0] / 1000, open: r[1], high: r[2], low: r[3], close: r[4] })));
  if (TRADE && TRADE.symbol === SYM) {
    const lines = [
      TRADE.status === "pending_limit" && TRADE.limit ? { p: TRADE.limit, t: "Лимит", c: col.ac, s: 1 } : null,
      TRADE.entry ? { p: TRADE.entry, t: "Вход", c: col.ac, s: 0 } : null,
      TRADE.stop ? { p: TRADE.stop, t: "Стоп", c: col.bad, s: 0 } : null,
      TRADE.take ? { p: TRADE.take, t: "Цель", c: col.ok, s: 0 } : null,
      TRADE.liq ? { p: TRADE.liq, t: "Ликвидация", c: col.warn, s: 2 } : null,
      TRADE.exit ? { p: TRADE.exit, t: "Выход", c: col.tx, s: 1 } : null].filter(Boolean);
    for (const L of lines) c.createPriceLine({ price: L.p, color: L.c, lineWidth: 1, lineStyle: L.s, axisLabelVisible: true, title: L.t });
  }
  const v = ch.addSeries(LC.HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
  ch.priceScale("vol").applyOptions({ scaleMargins: { top: 0.86, bottom: 0 } });
  v.setData(d.rows.map((r) => ({ time: r[0] / 1000, value: r[5], color: (r[4] >= r[1] ? col.ok : col.bad) + "55" })));
  const line = (data, color, width, style, title, pane = 0) => {
    const s = ch.addSeries(LC.LineSeries, { color, lineWidth: width, lineStyle: style, lastValueVisible: Boolean(title), title: title || "",
      priceLineVisible: false, crosshairMarkerVisible: false }, pane);
    s.setData(pts(data));
    return s;
  };
  const pl = (series, price, color, title, style, axis) => price && series.createPriceLine({ price, color, lineWidth: 1, lineStyle: style,
    axisLabelVisible: axis !== false, title });
  if (ta) {
    if (TA.ema) [["20", col.warn], ["50", col.ac], ["200", col.tx2]].forEach(([n, cl]) => ta.ema[n] && line(ta.ema[n], cl, n === "200" ? 2 : 1, 0, ""));
    if (TA.bb) { line(ta.bb.upper, col.tx3, 1, 2, ""); line(ta.bb.lower, col.tx3, 1, 2, ""); }
    if (TA.vwap) { line(ta.vwap.period, col.tx, 2, 2, "VWAP"); if (ta.vwap.day) line(ta.vwap.day, col.tx2, 1, 1, "VWAP сут."); }
    if (TA.lines) for (const tl of ta.trend_lines) line(tl.points, tl.kind === "lows" ? col.ok : col.bad, 2, tl.broken ? 2 : 0, "");
    if (TA.liq) for (const x of ta.liquidity) pl(c, x.price, col.ac, x.short, 4);
    if (TA.profile && ta.profile) { pl(c, ta.profile.poc, col.warn, "POC", 2); pl(c, ta.profile.vah, col.tx3, "VAH", 1, false); pl(c, ta.profile.val, col.tx3, "VAL", 1, false); }
    c.attachPrimitive(new Bands(ta.zones, ta.profile, col, TA));
    const mk = [];
    for (const m of ta.markers) {
      if (m.kind === "setup" ? !TA.setups : !TA.marks) continue;
      const color = m.kind === "setup" ? col.ac : m.up ? col.ok : col.bad;
      const shape = m.kind === "structure" ? "circle" : m.kind === "setup" ? "square" : m.up ? "arrowUp" : "arrowDown";
      mk.push({ time: m.time, position: m.position, color, shape, text: m.text, size: m.kind === "structure" ? 0.4 : 1 });
    }
    if (mk.length && LC.createSeriesMarkers) LC.createSeriesMarkers(c, mk);
    let pane = 1;
    if (TA.rsi && ta.rsi.length) {
      const r = line(ta.rsi, col.ac, 1, 0, "RSI", pane);
      pl(r, 70, col.bad, "70", 2, false); pl(r, 30, col.ok, "30", 2, false);
      pane += 1;
    }
    if (TA.macd && ta.macd.line.length) {
      const hst = ch.addSeries(LC.HistogramSeries, { lastValueVisible: false, priceLineVisible: false }, pane);
      hst.setData(ta.macd.hist.map(([time, value]) => ({ time, value, color: (value >= 0 ? col.ok : col.bad) + "88" })));
      line(ta.macd.line, col.ac, 1, 0, "MACD", pane); line(ta.macd.avg, col.warn, 1, 0, "", pane);
    }
    try { ch.panes().slice(1).forEach((p) => p.setHeight(96)); } catch { /* высота панели — по умолчанию */ }
  } else if (!focus) {
    const s = d.summary || {};
    (s.supports || []).forEach((p, i) => pl(c, p, col.ok, "поддержка" + (i ? " 2" : ""), 3));
    (s.resistances || []).forEach((p, i) => pl(c, p, col.bad, "сопротивление" + (i ? " 2" : ""), 3));
  }
  const sc = (d.summary || {}).scenario;
  if (!focus) {                                         // в режиме сделки — только её линии, правая шкала не перегружена
    if (sc && sc.direction === "long") { pl(c, sc.entry, col.ac, "точка входа", 0); pl(c, sc.stop, col.bad, "стоп", 0); pl(c, sc.take, col.ok, "цель", 0); }
    for (const p of d.positions || []) { pl(c, p.entry_price, col.ac, "демо: вход", 1); pl(c, p.stop_price, col.bad, "демо: стоп", 1); pl(c, p.take_price, col.ok, "демо: цель", 1); }
  }
  const n = d.rows.length;
  whenSized(wrap, () => { if (n > VISIBLE) ch.timeScale().setVisibleLogicalRange({ from: n - VISIBLE, to: n + 3 }); else ch.timeScale().fitContent(); });
  CHART = ch;
}

function legend(LC, box) {
  return el("div", { class: "tfs ta-chips" }, ...LAYERS.map(([k, t]) => {
    const b = el("button", { class: "sm", "aria-pressed": String(TA[k]) }, t);
    b.onclick = () => {
      TA = { ...TA, [k]: !TA[k] };
      try { localStorage.setItem(TA_KEY, JSON.stringify(TA)); } catch { /* приватный режим браузера */ }
      b.setAttribute("aria-pressed", String(TA[k]));
      if (LAST) draw(LC, box, LAST);
    };
    return b;
  }));
}

function five(d) {
  const s = d.summary || {};
  const sc = s.scenario;
  const lv = [(s.supports || []).length ? "поддержка " + s.supports.map(px).join(" / ") : null,
    (s.resistances || []).length ? "сопротивление " + s.resistances.map(px).join(" / ") : null].filter(Boolean).join(" · ");
  const scen = sc ? `${sc.title} ${sc.direction.toUpperCase()}: точка входа ${px(sc.entry)} · стоп ${px(sc.stop)} · цель ${px(sc.take)} · R:R ${num(sc.rr, 2)}`
    : "условия стратегий не выполнены — ждать";
  const cost = s.costs_round_trip_pct == null ? "—"
    : `комиссия и проскальзывание за круг ${num(s.costs_round_trip_pct, 2)}%` + (sc ? ` · R:R после комиссии ${num(sc.rr_net, 2)}` : "");
  const [cls, verdict] = stText(s.status);
  const ta = d.ta && d.ta.ok ? d.ta.text : null;
  const ln = (k, t) => el("div", {}, el("b", {}, k), el("span", {}, t));
  return el("div", { class: "five" },
    el("div", {}, el("b", {}, "Итог " + TFL[d.tf]), el("span", { class: "verdict " + cls }, verdict)),
    ln("Тренд", (s.trend || "—") + (s.rsi != null ? ` · RSI ${num(s.rsi, 0)}` : "")),
    ln("Уровни", lv || "—"),
    ln("Паттерны", (s.patterns || []).join(", ") || "нет"),
    ln("Сценарий", scen),
    ta && ta.zones ? ln("Зоны", ta.zones) : null,
    ta && ta.average ? ln("Средняя цена", ta.average) : null,
    ta && ta.liquidity ? ln("Ликвидность", ta.liquidity) : null,
    ta && ta.profile ? ln("Объём", "профиль объёма периода: " + ta.profile) : null,
    ta && ta.trend_lines ? ln("Линии", ta.trend_lines) : null,
    ln("Издержки", cost),
    s.status === "NO DATA" ? ln("Данные", (s.quality_notes || []).join("; ") || "недостаточно") : null);
}

function manual(d, info) {
  const alp = d.venue === "alpaca";
  if (!d.live) return el("div", { class: "muted" }, "Демосделки — только по 20 самым торгуемым монетам (нужен поток котировок).");
  if (alp && info && !info.configured) return el("div", { class: "muted" }, "Демосделки Alpaca: " + info.text);
  const sc = (d.summary || {}).scenario;
  const long = sc && sc.direction === "long";
  const f = (label, val) => el("label", {}, label, el("input", { type: "number", step: "any", min: "0", value: val == null ? "" : String(val) }));
  const amt = f("Сумма, $", 1000), stop = f("Стоп", long ? sc.stop : null), take = f("Цель", long ? sc.take : null);
  const go = el("button", { class: "primary" }, "Открыть демопозицию LONG");
  go.onclick = () => busy(go, async () => {
    const v = (x) => Number($in(x).value);
    const body = { symbol: d.symbol, usd: v(amt), stop: v(stop), take: v(take), venue: d.venue };
    if (!(body.usd > 0 && body.stop > 0 && body.take > 0)) return toast("Заполните сумму, стоп и цель", "bad");
    const ask = alp ? `Отправить заявку LONG ${d.base} на $${body.usd} на paper-счёт Alpaca (стоп ${body.stop}, цель ${body.take})? Деньги демонстрационные.`
      : `Открыть виртуальную позицию ${d.base} на $${body.usd} (стоп ${body.stop}, цель ${body.take})? Реальной заявки не будет.`;
    if (!window.confirm(ask)) return;
    try {
      const r = await post("/api/owner/terminal/open", body);
      toast(r.fill ? `Открыта демопозиция ${d.base}: ${num(r.fill.qty, 6)} по ${px(r.fill.avg_price)}`
        : `Заявка ${d.base} отправлена, исполнение сверяется`, "ok");
      invalidate("/api/owner/terminal/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  return el("div", { class: "form" }, el("b", {}, alp ? "Демосделка вручную (paper-счёт Alpaca)" : "Демосделка вручную (виртуальный счёт)"),
    el("div", { class: "tfs" }, amt, stop, take), go,
    el("small", {}, alp ? "Заявка по рынку на paper-счёте Alpaca, комиссия по тарифу Alpaca 0,25%. R:R по текущей цене — не ниже 1,5. "
      + "Стоп и цель проверяются раз в минуту." : "Открытие по рынку по цене Gemini с комиссией и проскальзыванием. R:R по цене исполнения — не ниже 1,5."));
}
const $in = (label) => label.querySelector("input");

export async function render(box, { force }) {
  const mv = location.hash.match(/[?&]v=(gemini|alpaca)/);
  if (mv) setVenue(mv[1]);
  const V = venue();
  const m = location.hash.match(/[?&]s=([A-Za-z0-9%/]+)/);
  if (m) SYMS[V] = decodeURIComponent(m[1]);
  const ov = await load("/api/owner/terminal/overview" + vq(V), 30000, force);
  const coins = ov.coins || [];
  const hit = coins.find((c) => c.symbol === SYMS[V] || c.base === SYMS[V]);
  if (hit) SYMS[V] = hit.symbol; else if (coins.length) SYMS[V] = coins[0].symbol;
  SYM = SYMS[V];
  if (TRADE && TRADE.fresh && TRADE.symbol === SYM) {   // график открыт по сделке — сразу её ТФ
    TRADE.fresh = false;
    if (TRADE.tf && TFL[TRADE.tf]) TF = TRADE.tf;
  }
  if (TRADE && TRADE.symbol !== SYM) FOCUS = false;      // другая монета — обычный вид
  if (INTRADAY.includes(TF) && !(DETAIL[V] || []).includes(SYM)) TF = "4h";
  const vinfo = (ov.venues || {})[V];
  const longs = coins.filter((c) => ["4h", "1d"].some((t) => ((c.tfs[t] || {}).scenario || {}).status === "LONG SETUP")).length;
  const ax = ov.auto_exec || {};
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  const top = el("div", { class: "top-kpis" },
    kp("монет разобрано за этот час", `${ov.scanned_this_hour} из ${ov.total}`),
    kp("сценариев LONG на 4H/1D", String(longs), longs ? "ok" : ""),
    V === "alpaca" ? kp(`Alpaca Paper · открыто ${ov.demo.open} · результат`, usd(ov.demo.realized_pnl_usd), "")
      : kp(`демосчёт · открыто ${ov.demo.open}`, usd(ov.demo.cash_usd, 0)),
    kp("автоторговля", ax.enabled ? "включена" : "выключена", ax.enabled ? "ok" : "warn"));
  const vb = venueBar(V, ov.venues);
  if (!coins.length) {
    box.replaceChildren(el("div", { class: "tm" }, vb, top, empty(V === "alpaca"
      ? "Первый обход монет Alpaca ещё идёт: история свечей загружается по 3 монеты в минуту, затем каждую минуту разбираются 8 монет."
      : "Первый обход монет ещё идёт: каждую минуту разбираются 8 монет, полный круг — около 10 минут после начала часа.")));
    return null;
  }
  const list = el("div", { class: "list" });
  const fill = () => list.replaceChildren(...coins.filter((c) => !Q || c.base.includes(Q.toUpperCase())).map((c) => {
    const [cls, t] = stText((c.tfs["4h"] || {}).status);
    // Название монеты переносится, а не обрезается: колонка имени — minmax(0, 1fr), без nowrap и без обрезки.
    const wrap = "min-width:0;white-space:normal;overflow-wrap:anywhere";
    const b = el("button", { class: "coin" + (c.thin ? " thin" : ""), "aria-current": String(c.symbol === SYM),
      title: c.thin ? "тонкий рынок: демосделок нет" : "", style: `${wrap};grid-template-columns:minmax(0,1fr) auto` },
      el("b", { style: wrap }, c.base), el("span", { class: "px" }, px(c.price)),
      el("small", { class: cls, style: wrap }, "4H: " + t + (c.thin ? " · тонкий рынок" : "")), el("small", { class: "px" }, chg(c.chg24h_pct)));
    b.onclick = () => { SYMS[V] = c.symbol; history.replaceState(null, "", "#/market"); rerender(); };
    return b;
  }));
  const search = el("input", { type: "search", placeholder: "Поиск монеты", value: Q, "aria-label": "Поиск монеты" });
  search.oninput = () => { Q = search.value.trim(); fill(); };
  fill();
  const d = await load(`/api/owner/terminal/chart?symbol=${encodeURIComponent(SYM)}&tf=${TF}` + vq(V, "&"), 30000, force);
  const cur = coins.find((c) => c.symbol === SYM) || {};
  const tfs = el("div", { class: "tfs" }, el("b", { style: "font-size:var(--fs-6)" }, cur.base || SYM), el("span", { class: "px" }, px(cur.price)),
    chg(cur.chg24h_pct), el("span", { class: "grow" }),
    ...(d.tfs || []).map((t) => {
      const b = el("button", { class: "sm", "aria-pressed": String(t === TF) }, TFL[t]);
      b.onclick = () => { TF = t; rerender(); };
      return b;
    }));
  const chartBox = el("div", { class: "chartbox" });
  const LC = await lib();
  LEGEND = LC ? legend(LC, chartBox) : null;
  if (LEGEND) LEGEND.hidden = Boolean(TRADE && TRADE.symbol === SYM && FOCUS);
  const right = el("div", { class: "card", style: "display:grid;gap:var(--sp-4)" }, tfs, chartBox,
    LEGEND, five(d),
    el("div", { class: "muted" }, `${d.source} · оборот ${usd(cur.liq_usd, 0)}/сутки · обновлено ${ago(cur.updated_at_ms)}`),
    manual(d, vinfo));
  box.replaceChildren(el("div", { class: "tm" }, vb, top, el("div", { class: "split" }, el("div", { class: "coins" }, search, list), right)));
  LAST = d;
  if (LC && d.rows && d.rows.length) draw(LC, chartBox, d); else chartBox.replaceChildren(empty("График недоступен: нет закрытых свечей"));
  return () => { if (CHART) { try { CHART.remove(); } catch { /* уже удалён */ } CHART = null; } };
}
