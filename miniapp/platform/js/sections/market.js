// Рынок — простой терминал: монеты Gemini (личный режим владельца), крупный график выбранной монеты и пять строк
// анализа: тренд, уровни, паттерны, сценарий, издержки. Ручная демопозиция — виртуальный счёт, реальных заявок нет.
import { el, num, usd, ago, load, post, toast, invalidate, busy, empty } from "../core.js";

let SYM = "BTCUSD";
let TF = "4h";
let Q = "";
let LWC = null;
let CHART = null;
const DETAIL = ["BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "DOGEUSD"];        // для них есть 15M
const TFL = { "15m": "15M", "1h": "1H", "4h": "4H", "1d": "1D" };
const ST = { "LONG SETUP": ["up", "LONG"], "SHORT SETUP": ["down", "SHORT · только наблюдение"],
  "BLOCKED BY COSTS": ["muted", "не окупает комиссию"], "BLOCKED BY RISK": ["muted", "риск вне правил"],
  WAIT: ["muted", "ждать"], "NO DATA": ["muted", "нет данных"] };
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const px = (x) => (x == null ? "—" : num(x, Math.abs(x) >= 100 ? 2 : 6));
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

function ema(rows, n) {
  const k = 2 / (n + 1), out = []; let e = null;
  rows.forEach((r, i) => { e = e == null ? r[4] : r[4] * k + e * (1 - k); if (i >= n - 1) out.push({ time: r[0] / 1000, value: e }); });
  return out;
}

function draw(LC, box, d) {
  if (CHART) { try { CHART.remove(); } catch { /* уже удалён */ } CHART = null; }
  const wrap = el("div", { class: "lwc" });
  box.replaceChildren(wrap);
  const up = css("--ok"), dn = css("--bad"), line = css("--line"), tx = css("--tx2");
  const ch = LC.createChart(wrap, { autoSize: true,
    layout: { background: { type: "solid", color: css("--s1") }, textColor: tx, attributionLogo: true, fontFamily: css("--font"), fontSize: 13 },
    grid: { vertLines: { color: line }, horzLines: { color: line } }, crosshair: { mode: LC.CrosshairMode.Normal },
    rightPriceScale: { borderColor: line }, timeScale: { borderColor: line, timeVisible: d.tf !== "1d", secondsVisible: false },
    localization: { locale: "ru-RU", timeFormatter: (t) => new Date(t * 1000).toISOString().replace("T", " ").slice(0, 16) + "Z" } });
  const c = ch.addSeries(LC.CandlestickSeries, { upColor: up, downColor: dn, borderVisible: false, wickUpColor: up, wickDownColor: dn });
  c.setData(d.rows.map((r) => ({ time: r[0] / 1000, open: r[1], high: r[2], low: r[3], close: r[4] })));
  const v = ch.addSeries(LC.HistogramSeries, { priceFormat: { type: "volume" }, priceScaleId: "vol", lastValueVisible: false, priceLineVisible: false });
  ch.priceScale("vol").applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });
  v.setData(d.rows.map((r) => ({ time: r[0] / 1000, value: r[5], color: (r[4] >= r[1] ? up : dn) + "55" })));
  for (const [n, col] of [[20, css("--warn")], [50, css("--ac")]]) {
    const s = ch.addSeries(LC.LineSeries, { color: col, lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false });
    s.setData(ema(d.rows, n));
  }
  const pl = (price, color, title, style) => price && c.createPriceLine({ price, color, lineWidth: 1, lineStyle: style, axisLabelVisible: true, title });
  const s = d.summary || {};
  (s.supports || []).forEach((p, i) => pl(p, up, "поддержка" + (i ? " 2" : ""), 3));
  (s.resistances || []).forEach((p, i) => pl(p, dn, "сопротивление" + (i ? " 2" : ""), 3));
  const sc = s.scenario;
  if (sc && sc.direction === "long") { pl(sc.entry, css("--ac"), "точка входа", 0); pl(sc.stop, dn, "стоп", 0); pl(sc.take, up, "цель", 0); }
  for (const p of d.positions || []) { pl(p.entry_price, css("--ac"), "демо: вход", 1); pl(p.stop_price, dn, "демо: стоп", 1); pl(p.take_price, up, "демо: цель", 1); }
  ch.timeScale().fitContent();
  CHART = ch;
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
  const ln = (k, t) => el("div", {}, el("b", {}, k), el("span", {}, t));
  return el("div", { class: "five" },
    el("div", {}, el("b", {}, "Итог " + TFL[d.tf]), el("span", { class: "verdict " + cls }, verdict)),
    ln("Тренд", (s.trend || "—") + (s.rsi != null ? ` · RSI ${num(s.rsi, 0)}` : "")),
    ln("Уровни", lv || "—"),
    ln("Паттерны", (s.patterns || []).join(", ") || "нет"),
    ln("Сценарий", scen),
    ln("Издержки", cost),
    s.status === "NO DATA" ? ln("Данные", (s.quality_notes || []).join("; ") || "недостаточно") : null);
}

function manual(d) {
  if (!d.live) return el("div", { class: "muted" }, "Демосделки — только по 20 самым торгуемым монетам (нужен поток котировок).");
  const sc = (d.summary || {}).scenario;
  const long = sc && sc.direction === "long";
  const f = (label, val) => el("label", {}, label, el("input", { type: "number", step: "any", min: "0", value: val == null ? "" : String(val) }));
  const amt = f("Сумма, $", 1000), stop = f("Стоп", long ? sc.stop : null), take = f("Цель", long ? sc.take : null);
  const go = el("button", { class: "primary" }, "Открыть демопозицию LONG");
  go.onclick = () => busy(go, async () => {
    const v = (x) => Number($in(x).value);
    const body = { symbol: d.symbol, usd: v(amt), stop: v(stop), take: v(take) };
    if (!(body.usd > 0 && body.stop > 0 && body.take > 0)) return toast("Заполните сумму, стоп и цель", "bad");
    if (!window.confirm(`Открыть виртуальную позицию ${d.base} на $${body.usd} (стоп ${body.stop}, цель ${body.take})? Реальной заявки не будет.`)) return;
    try {
      const r = await post("/api/owner/terminal/open", body);
      toast(`Открыта демопозиция ${d.base}: ${num(r.fill.qty, 6)} по ${px(r.fill.avg_price)}`, "ok");
      invalidate("/api/owner/terminal/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  return el("div", { class: "form" }, el("b", {}, "Демосделка вручную (виртуальный счёт)"),
    el("div", { class: "tfs" }, amt, stop, take), go,
    el("small", {}, "Открытие по рынку по цене Gemini с комиссией и проскальзыванием. R:R по цене исполнения — не ниже 1,5."));
}
const $in = (label) => label.querySelector("input");

export async function render(box, { force }) {
  const m = location.hash.match(/[?&]s=([A-Z0-9]+)/);
  if (m) SYM = m[1];
  const ov = await load("/api/owner/terminal/overview", 30000, force);
  const coins = ov.coins || [];
  if (!coins.find((c) => c.symbol === SYM) && coins.length) SYM = coins[0].symbol;
  if (TF === "15m" && !DETAIL.includes(SYM)) TF = "4h";
  const longs = coins.filter((c) => ["4h", "1d"].some((t) => ((c.tfs[t] || {}).scenario || {}).status === "LONG SETUP")).length;
  const ax = ov.auto_exec || {};
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  const top = el("div", { class: "top-kpis" },
    kp("монет разобрано за этот час", `${ov.scanned_this_hour} из ${ov.total}`),
    kp("сценариев LONG на 4H/1D", String(longs), longs ? "ok" : ""),
    kp(`демосчёт · открыто ${ov.demo.open}`, usd(ov.demo.cash_usd, 0)),
    kp("автоторговля", ax.enabled ? "включена" : "выключена", ax.enabled ? "ok" : "warn"));
  if (!coins.length) {
    box.replaceChildren(el("div", { class: "tm" }, top, empty("Первый обход монет ещё идёт: каждую минуту разбираются 8 монет, "
      + "полный круг — около 10 минут после начала часа.")));
    return null;
  }
  const list = el("div", { class: "list" });
  const fill = () => list.replaceChildren(...coins.filter((c) => !Q || c.base.includes(Q.toUpperCase())).map((c) => {
    const [cls, t] = stText((c.tfs["4h"] || {}).status);
    const b = el("button", { class: "coin" + (c.thin ? " thin" : ""), "aria-current": String(c.symbol === SYM),
      title: c.thin ? "тонкий рынок: демосделок нет" : "" },
      el("b", {}, c.base), el("span", { class: "px" }, px(c.price)),
      el("small", { class: cls }, "4H: " + t + (c.thin ? " · тонкий рынок" : "")), el("small", { class: "px" }, chg(c.chg24h_pct)));
    b.onclick = () => { SYM = c.symbol; history.replaceState(null, "", "#/market"); rerender(); };
    return b;
  }));
  const search = el("input", { type: "search", placeholder: "Поиск монеты", value: Q, "aria-label": "Поиск монеты" });
  search.oninput = () => { Q = search.value.trim(); fill(); };
  fill();
  const d = await load(`/api/owner/terminal/chart?symbol=${SYM}&tf=${TF}`, 30000, force);
  const cur = coins.find((c) => c.symbol === SYM) || {};
  const tfs = el("div", { class: "tfs" }, el("b", { style: "font-size:var(--fs-6)" }, cur.base || SYM), el("span", { class: "px" }, px(cur.price)),
    chg(cur.chg24h_pct), el("span", { class: "grow" }),
    ...(d.tfs || []).map((t) => {
      const b = el("button", { class: "sm", "aria-pressed": String(t === TF) }, TFL[t]);
      b.onclick = () => { TF = t; rerender(); };
      return b;
    }));
  const chartBox = el("div", { class: "chartbox" });
  const right = el("div", { class: "card", style: "display:grid;gap:var(--sp-4)" }, tfs, chartBox, five(d),
    el("div", { class: "muted" }, `${d.source} · оборот ${usd(cur.liq_usd, 0)}/сутки · обновлено ${ago(cur.updated_at_ms)}`),
    manual(d));
  box.replaceChildren(el("div", { class: "tm" }, top, el("div", { class: "split" }, el("div", { class: "coins" }, search, list), right)));
  const LC = await lib();
  if (LC && d.rows && d.rows.length) draw(LC, chartBox, d); else chartBox.replaceChildren(empty("График недоступен: нет закрытых свечей"));
  return () => { if (CHART) { try { CHART.remove(); } catch { /* уже удалён */ } CHART = null; } };
}
