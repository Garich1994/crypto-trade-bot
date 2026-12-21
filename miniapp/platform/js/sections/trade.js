// Одна сделка: график с паттерном, который увидел агент, зонами стопа и цели, точками входа и выхода — и её ход по шагам.
// Открытая сделка живёт как в терминале биржи: раз в 5 секунд — цена, PnL, линия цены и последняя свеча на графике
// (график не перестраивается; общее автообновление раздела для этой страницы выключено).
import { el, usd, num, api, load, empty } from "../core.js";
import { lib, colors, px, whenSized, Shapes, options } from "../chart.js";
import { closeBtn, cancelBtn, fxDate, strategyName, REASON } from "./demo.js";

let CHART = null, LIVE = { timer: 0, series: null, line: null, bar: null, step: 0 };
const LIVE_MS = 5000;
const TF_SEC = { "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400 };
const drop = () => {
  clearInterval(LIVE.timer);
  LIVE = { timer: 0, series: null, line: null, bar: null, step: 0 };
  if (CHART) { try { CHART.remove(); } catch { /* уже удалён */ } CHART = null; }
};
const signed = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + usd(x));
const tone = (x) => (x > 0 ? "up" : x < 0 ? "down" : "");

// Шапка сделки: цена и PnL сейчас (открытая) или итог (закрытая), маржа, объём с плечом, риск до стопа и цель.
function liveHead(p) {
  const n = { pnl: el("b", { class: "big num" }), price: el("span", { class: "num" }), risk: el("b", { class: "num down" }),
    reward: el("b", { class: "num up" }), state: el("small", { class: "muted" }) };
  const kp = (label, val) => el("div", {}, el("span", { class: "muted" }, label), val);
  const box = el("div", { class: "live" }, el("div", { class: "now" }, n.pnl, el("div", {}, n.price, " ", n.state)),
    el("div", { class: "kps" }, kp("Маржа", el("b", { class: "num" }, usd(p.margin_usd, 0))),
      kp("Позиция", el("b", { class: "num" }, `${usd(p.notional_usd, 0)} · ${p.leverage}x`)),
      kp("Риск до стопа", n.risk), kp("До цели", n.reward)));
  const paint = (q, lv, src) => {
    const open = q.status === "open", net = open ? lv.unrealized_net_usd : q.net_pnl_usd;
    n.risk.textContent = signed(lv.to_stop_usd); n.reward.textContent = signed(lv.to_take_usd);
    if (open || q.status === "closed") {
      const pctm = net == null || !q.margin_usd ? null : net / q.margin_usd * 100;
      n.pnl.textContent = net == null ? "нет котировки" : `${signed(net)} · ${pctm > 0 ? "+" : ""}${num(pctm, 1)}%`;
      n.pnl.className = "big num " + tone(net);
    } else {
      n.pnl.textContent = q.status === "pending_limit" ? "ждёт цены" : "не исполнена"; n.pnl.className = "big muted";
    }
    const price = open ? lv.mark : lv.price;
    n.price.textContent = q.status === "closed" ? `выход ${px(q.exit_price)}` : price == null ? "" : `цена ${px(price)}`;
    n.state.textContent = open || q.status === "pending_limit" ? `· ${src ? "цена " + src + " · " : ""}обновляется каждые 5 с` : "";
  };
  return { box, paint };
}

// Движение цены на графике без перестройки: линия «Сейчас» и последняя свеча по средней цене.
function liveChart(lv) {
  const s = LIVE.series, price = lv.mark != null ? lv.mark : lv.price;
  if (!s || price == null) return;
  if (LIVE.line) LIVE.line.applyOptions({ price }); else LIVE.line = s.createPriceLine({ price, color: colors().tx, lineWidth: 1, lineStyle: 0, axisLabelVisible: true, title: "Сейчас" });
  const mid = lv.price != null ? lv.price : price, t = Math.floor(Date.now() / 1000 / LIVE.step) * LIVE.step, b = LIVE.bar;
  if (!b || t < b.time) return;
  LIVE.bar = t === b.time ? { ...b, high: Math.max(b.high, mid), low: Math.min(b.low, mid), close: mid } : { time: t, open: mid, high: mid, low: mid, close: mid };
  s.update(LIVE.bar);
}

function draw(LC, box, p, s) {
  drop();
  const col = colors(), long = p.side === "long";
  const wrap = el("div", { class: "lwc tall" });
  box.replaceChildren(wrap);
  const ch = LC.createChart(wrap, options(LC, col, s.tf));
  const at = s.rows.map((r) => r[0] / 1000), last = at[at.length - 1];
  const levels = [s.entry ? s.entry.price : p.limit_price, p.stop_price, p.take_price].filter((x) => x != null);
  const c = ch.addSeries(LC.CandlestickSeries, { upColor: col.ok, downColor: col.bad, borderVisible: false, wickUpColor: col.ok, wickDownColor: col.bad,
    lastValueVisible: p.status === "open", priceLineVisible: false, priceFormat: { type: "custom", minMove: 1e-8, formatter: px },
    autoscaleInfoProvider: (orig) => {                      // вход, стоп и цель всегда на экране
      const r = orig();
      if (!r || !r.priceRange) return r;
      return { ...r, priceRange: { minValue: Math.min(r.priceRange.minValue, ...levels), maxValue: Math.max(r.priceRange.maxValue, ...levels) } };
    } });
  const bars = s.rows.map((r) => ({ time: r[0] / 1000, open: r[1], high: r[2], low: r[3], close: r[4] }));
  c.setData(bars);
  if (p.status === "open" || p.status === "pending_limit") LIVE = { ...LIVE, series: c, bar: bars[bars.length - 1], step: TF_SEC[s.tf] || 900 };
  for (const [data, color] of [[s.ema20, col.warn], [s.ema50, col.ac]])
    ch.addSeries(LC.LineSeries, { color, lineWidth: 1, lastValueVisible: false, priceLineVisible: false, crosshairMarkerVisible: false })
      .setData(data.map(([time, value]) => ({ time, value })));
  const line = (price, color, title) => price != null && c.createPriceLine({ price, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title });
  line(p.take_price, col.ok, "Цель"); line(p.stop_price, col.bad, "Стоп");
  line(s.entry ? s.entry.price : p.limit_price, col.tx2, s.entry ? "Вход" : "Заявка");
  const boxes = [], lines = [], labels = [], f = s.pattern;
  if (s.entry) {
    const z = { from: s.entry.time, to: s.exit ? s.exit.time : last }, e = s.entry.price;
    boxes.push({ ...z, low: Math.min(e, p.stop_price), high: Math.max(e, p.stop_price), color: col.bad, alpha: 0.14 },
      { ...z, low: Math.min(e, p.take_price), high: Math.max(e, p.take_price), color: col.ok, alpha: 0.12 });
  }
  if (f) {
    boxes.push(...f.boxes.map((b) => ({ ...b, color: col.ac, alpha: 0.16 })));
    lines.push({ points: f.points, color: col.tx, width: 2 });
    f.points.forEach((q, i) => {
      const prev = f.points[i - 1] || f.points[i + 1];
      if (q.text) labels.push({ time: q.time, price: q.price, text: q.text, color: col.tx2, above: q.price >= prev.price });
    });
  }
  if (s.entry) labels.push({ time: s.entry.time, price: s.entry.price, text: (long ? "LONG " : "SHORT ") + px(s.entry.price), color: col.ac, above: long, dot: true });
  if (s.exit) {
    const good = p.net_pnl_usd > 0;
    labels.push({ time: s.exit.time, price: s.exit.price, text: `${REASON[s.exit.reason] || s.exit.reason} ${px(s.exit.price)}`, color: good ? col.ok : col.bad,
      above: s.exit.price >= s.entry.price, dot: true });
  }
  c.attachPrimitive(new Shapes({ boxes, lines, labels }, col));
  // на экране — паттерн и вся сделка; остальная история доступна прокруткой
  const i0 = f ? at.indexOf(f.points[0].time) : s.decision ? at.indexOf(s.decision.time) : at.length;
  const i1 = s.exit ? at.indexOf(s.exit.time) : at.length - 1;
  whenSized(wrap, () => ch.timeScale().setVisibleLogicalRange({ from: Math.max(-2, Math.min(i0, at.length - 40) - 12), to: Math.min(Math.max(i1, 0) + 12, at.length + 5) }));
  CHART = ch;
}

export async function render(box, { force }) {
  const id = (location.hash.match(/[?&]id=([A-Za-z0-9_]+)/) || [])[1];
  if (!id) { box.replaceChildren(empty("Сделка не выбрана. Откройте её из списка «Сделки».")); return null; }
  const [d, first] = await Promise.all([load("/api/owner/terminal/futures/trade?id=" + id, 30000, force),
    api("/api/owner/terminal/futures/live?id=" + id).catch(() => null)]);
  const p = d.position, s = d.story, long = p.side === "long", net = p.net_pnl_usd;
  // карточка решения агента: уровни и причины в том же виде, что в Telegram
  const card = d.card ? el("div", { class: "why" }, ...d.card.lines.filter((t) => t).map((t, i) =>
    el(i < 2 || t.endsWith(":") ? "b" : "div", { class: t.startsWith("•") ? "muted" : "" }, t))) : null;
  const chartBox = el("div", { class: "chartbox" });
  const live = liveHead(p);
  live.paint(first ? first.position : p, first ? first.live : { to_stop_usd: null, to_take_usd: null }, first && first.quotes_source);
  const head = el("div", { class: "trade-head" }, el("a", { class: "back", href: "#/demo" }, "← Сделки"),
    el("div", {}, el("h1", {}, p.symbol.split("/")[0], " ", el("span", { class: long ? "up" : "down" }, long ? "LONG" : "SHORT")),
      el("small", { class: "muted" }, [p.tf ? p.tf.toUpperCase() : `свечи ${s.tf.toUpperCase()}`, p.strategy || !s.pattern ? strategyName(p) : s.pattern.title.toLowerCase(), p.leverage + "x", "маржа " + usd(p.margin_usd, 0)].join(" · "))),
    live.box, p.status === "open" ? closeBtn(p) : p.status === "pending_limit" ? cancelBtn(p) : null);
  const steps = el("ol", { class: "steps" }, ...s.steps.map((x) => el("li", {}, el("b", {}, x.title), x.at_ms ? el("time", {}, fxDate(x.at_ms)) : null,
    ...x.lines.map((t) => el("div", { class: "muted" }, t)))));
  const fees = [p.entry_fee_usd, p.exit_fee_usd].filter((x) => x != null).reduce((a, b) => a + b, 0);
  box.replaceChildren(el("div", { class: "tm" }, head,
    s.warning ? el("div", { class: "alert" }, s.warning) : null,
    el("div", { class: "trade-grid" }, el("div", {}, chartBox,
      el("div", { class: "keys muted" }, s.pattern ? el("span", {}, "линия — паттерн") : null, el("span", { class: "k20" }, "EMA20"), el("span", { class: "k50" }, "EMA50"),
        el("span", {}, "зелёная зона — до цели"), el("span", {}, "красная — до стопа"),
        d.candles_source ? el("span", {}, "свечи: " + d.candles_source) : null)),
    el("aside", {}, card, steps, el("div", { class: "muted" }, `Комиссии ${usd(fees)}` + (p.liq_price != null ? ` · ликвидация ${px(p.liq_price)}` : "")
      + (p.status === "closed" && p.margin_usd ? ` · ${num(net / p.margin_usd * 100, 1)}% к марже` : ""))))));
  const LC = await lib();
  if (LC && s.rows.length) draw(LC, chartBox, p, s); else chartBox.replaceChildren(empty("График недоступен: нет свечей за время сделки"));
  if (first && first.live) liveChart(first.live);
  if (p.status === "open" || p.status === "pending_limit") {
    LIVE.timer = setInterval(async () => {
      if (document.visibilityState !== "visible" || !box.isConnected) return;
      try {
        const r = await api("/api/owner/terminal/futures/live?id=" + id);
        if (r.position.status !== p.status) { window.dispatchEvent(new Event("cp:refresh")); return; }   // закрылась или исполнилась
        live.paint(r.position, r.live, r.quotes_source); liveChart(r.live);
      } catch { /* связь вернётся — следующий опрос через 5 с */ }
    }, LIVE_MS);
  }
  return drop;
}
