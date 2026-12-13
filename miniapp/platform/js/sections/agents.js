// Агенты — решения по монетам: направление, вход, стоп, цель, качество и одна причина. Агенты — правила и расчёты
// сервера (без языковой модели); текст строится из последнего разбора монеты, ничего не придумывается.
// По умолчанию — основные монеты (BTC, ETH, SOL, XRP) и только активные решения; остальное — за фильтром.
import { el, num, ago, load, empty } from "../core.js";
import { venue, vq, venueBar } from "../venue.js";

let SCOPE = "main";                                  // main — BTC, ETH, SOL, XRP; all — все монеты площадки
let STATUS = "active";                               // active — LONG и «не окупает комиссию»; all — ещё наблюдение и ждать
const SCOPES = { main: "Основные: BTC, ETH, SOL, XRP", all: "Все монеты" };
const STATUSES = { active: "Активные решения", all: "Все решения" };
const DIR_CLS = { LONG: "up", SHORT: "down" };
// Цены как в «Рынке»: до 2 знаков у крупных, до 8 значащих у мелких; запись без экспоненты.
const px = (x) => (x == null || !Number.isFinite(Number(x)) ? "—"
  : Number(x).toLocaleString("ru-RU", Math.abs(x) >= 100 ? { maximumFractionDigits: 2 } : { maximumSignificantDigits: 8 }));
const lvl = (s) => (s == null ? "—" : px(Number(s)));
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));
const choice = (k, text, cur, onPick) => {
  const b = el("button", { class: "sm", "aria-pressed": String(k === cur) }, text);
  b.onclick = () => onPick(k);
  return b;
};
const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", { style: "overflow-wrap:anywhere" }, val),
  el("span", {}, label));

function card(c, V) {
  const where = [c.tf ? c.tf.toUpperCase() : null, c.entry_mode && c.entry_mode !== "—" ? "вход: " + c.entry_mode : null]
    .filter(Boolean).join(" · ");
  return el("article", { class: "acard " + c.kind },
    el("h4", {}, el("a", { href: `#/market?s=${encodeURIComponent(c.symbol)}&v=${V}` }, c.base), el("span", { class: "px" }, px(c.price)),
      c.chg24h_pct == null ? null : el("span", { class: c.chg24h_pct >= 0 ? "up" : "down" }, (c.chg24h_pct > 0 ? "+" : "") + num(c.chg24h_pct, 2) + "%"),
      el("small", { class: "muted", style: "margin-left:auto" }, ago(c.updated_at_ms))),
    el("div", { class: "tfs" }, el("span", { class: "chip " + (DIR_CLS[c.direction] || "muted") }, c.direction || "—"),
      el("span", { class: "muted" }, where || "—")),
    el("div", { style: "display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:var(--sp-2)" },
      kp("Вход", lvl(c.entry)), kp("Стоп", lvl(c.stop), "bad"), kp("Цель", lvl(c.take), "ok")),
    c.move_text ? el("div", { class: "num", title: "Расчёт: уровни сценария и комиссии выбранного профиля" }, c.move_text) : null,
    el("div", { class: "muted" }, "Качество: " + (c.quality || "—")),
    el("div", {}, c.reason || "—"));
}

export async function render(box, { force }) {
  const V = venue();
  const d = await load(`/api/owner/terminal/agents?scope=${SCOPE}&status=${STATUS}` + vq(V, "&"), 30000, force);
  const cards = d.cards || [];
  const hidden = d.hidden_count;                     // сколько решений скрыто фильтрами (сервер)
  const scopeBar = el("div", { class: "tfs" }, el("b", {}, "Монеты:"),
    ...Object.entries(SCOPES).map(([k, t]) => choice(k, t, SCOPE, (v) => { SCOPE = v; rerender(); })));
  const statusBar = el("div", { class: "tfs" }, el("b", {}, "Решения:"),
    ...Object.entries(STATUSES).map(([k, t]) => choice(k, t, STATUS, (v) => { STATUS = v; rerender(); })));
  const hint = hidden ? el("div", { class: "muted" }, `Скрыто фильтром: ${hidden}. Чтобы увидеть их, выберите «Все монеты» или «Все решения».`) : null;
  box.replaceChildren(el("div", { class: "tm" }, venueBar(V, null),
    el("div", { class: "muted" }, d.note), el("div", { class: "muted" }, d.news), scopeBar, statusBar, hint,
    cards.length ? el("div", { class: "acards" }, ...cards.map((c) => card(c, V)))
      : empty(hidden ? "По выбранным фильтрам решений нет" : "Первый обход монет ещё идёт — решения появятся через несколько минут")));
  return null;
}
