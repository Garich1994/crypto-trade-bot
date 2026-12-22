// «Журнал»: все исполненные сделки виртуальных фьючерсов (открытые и закрытые) одной таблицей — фильтры по монете,
// таймфрейму, статусу и результату, сводка по отобранным; нажатие на строку открывает график сделки.
import { el, usd, num, load, table } from "../core.js";
import { px } from "../chart.js";
import { fxDate, strategyName, openTrade } from "./demo.js";

const F = { coin: "", tf: "", status: "", result: "" };          // переживает автообновление раздела
const EXIT = { take: "Цель", stop: "Стоп", liquidation: "Ликвидация", "вручную": "Вручную" };
const TFS = [["5m", "5M"], ["15m", "15M"], ["4h", "4H"], ["1d", "1D"]];
const coin = (s) => s.split("/")[0];
const signed = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + usd(x));
const tone = (x) => (x > 0 ? "up" : x < 0 ? "down" : "");

function pick(label, key, items, redraw) {
  const s = el("select", { "aria-label": label }, el("option", { value: "" }, label + ": все"), ...items.map(([v, t]) => el("option", { value: v }, t)));
  s.value = F[key];
  s.onchange = () => { F[key] = s.value; redraw(); };
  return s;
}

function keep(t) {
  const net = t.net_usd;
  return (!F.coin || coin(t.symbol) === F.coin) && (!F.tf || t.tf === F.tf) && (!F.status || t.status === F.status)
    && (!F.result || (F.result === "win" ? net > 0 : net != null && net <= 0));
}

function summary(rows) {
  const closed = rows.filter((t) => t.status === "closed" && t.net_usd != null);
  const wins = closed.filter((t) => t.net_usd > 0).length;
  const total = closed.reduce((a, t) => a + t.net_usd, 0);
  const nets = closed.map((t) => t.net_usd);
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", { class: cls || "" }, val), el("span", {}, label));
  return el("div", { class: "top-kpis" },
    kp("сделок (закрыто " + closed.length + ")", String(rows.length)),
    kp("побед среди закрытых", closed.length ? num(wins / closed.length * 100, 0) + "%" : "—"),
    kp("чистый PnL закрытых", closed.length ? signed(total) : "—", tone(total)),
    kp("лучшая", nets.length ? signed(Math.max(...nets)) : "—", "up"),
    kp("худшая", nets.length ? signed(Math.min(...nets)) : "—", "down"));
}

export async function render(box, { force }) {
  const d = await load("/api/owner/terminal/futures/journal", 20000, force);
  const all = d.trades || [];
  const coins = [...new Set(all.map((t) => coin(t.symbol)))].sort().map((c) => [c, c]);
  const out = el("div", {});
  const cols = [
    ["Дата", (t) => fxDate(t.filled_at_ms || t.created_at_ms)],
    ["Пара", (t) => el("b", {}, coin(t.symbol))],
    ["Направление", (t) => el("span", {}, el("span", { class: t.side === "long" ? "up" : "down" }, t.side === "long" ? "LONG" : "SHORT"), ` ${t.leverage}x`)],
    ["ТФ", (t) => (t.tf ? t.tf.toUpperCase() : strategyName(t))],
    ["Маржа / объём", (t) => `${usd(t.margin_usd, 0)} / ${usd(t.notional_usd, 0)}`, 1],
    ["Вход → выход", (t) => `${px(t.entry_price)} → ${t.status === "open" ? (t.mark == null ? "…" : px(t.mark)) : px(t.exit_price)}`, 1],
    ["Закрытие", (t) => (t.status === "open" ? el("span", { class: "muted" }, "открыта") : EXIT[t.exit_reason] || t.exit_reason || "—")],
    ["Чистый PnL", (t) => el("span", { class: tone(t.net_usd) }, t.net_usd == null ? "—" : `${signed(t.net_usd)} · ${t.net_pct > 0 ? "+" : ""}${num(t.net_pct, 1)}%`), 1],
    ["", (t) => el("a", { class: "btn sm", href: "#/trade?id=" + t.position_id }, "График")],
  ];
  const redraw = () => {
    const rows = all.filter(keep);
    out.replaceChildren(summary(rows), table(cols, rows, all.length ? "Под фильтр сделок нет" : "Сделок пока нет", { onRow: openTrade }));
  };
  const bar = el("div", { class: "filters" },
    pick("Монета", "coin", coins, redraw), pick("ТФ", "tf", TFS, redraw),
    pick("Статус", "status", [["open", "открытые"], ["closed", "закрытые"]], redraw),
    pick("Результат", "result", [["win", "прибыль"], ["loss", "убыток"]], redraw));
  redraw();
  box.replaceChildren(el("div", { class: "tm" }, bar, out,
    el("small", { class: "muted" }, (d.quotes_ok ? "" : "Котировок нет: открытые сделки без текущей оценки. ") + d.note)));
  return null;
}
