// Агенты — решения по монетам в пять строк: график, сценарий, риск, новости, итог. Агенты — правила и расчёты
// сервера (без языковой модели); текст строится из последнего разбора монеты, ничего не придумывается.
import { el, num, ago, load, empty } from "../core.js";
import { venue, vq, venueBar } from "../venue.js";

let FILTER = "all";
const KINDS = { all: "все", long: "LONG", cost: "не окупает комиссию", watch: "наблюдение", wait: "ждать" };
const px = (x) => (x == null ? "—" : num(x, Math.abs(x) >= 100 ? 2 : 6));
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

export async function render(box, { force }) {
  const V = venue();
  const d = await load("/api/owner/terminal/agents" + vq(V), 30000, force);
  const cards = d.cards || [];
  const count = (k) => (k === "all" ? cards.length : cards.filter((c) => c.kind === k).length);
  const bar = el("div", { class: "tfs" }, ...Object.entries(KINDS).map(([k, t]) => {
    const b = el("button", { class: "sm", "aria-pressed": String(k === FILTER) }, `${t} · ${count(k)}`);
    b.onclick = () => { FILTER = k; rerender(); };
    return b;
  }));
  const shown = cards.filter((c) => FILTER === "all" || c.kind === FILTER);
  const grid = el("div", { class: "acards" }, ...shown.map((c) => el("article", { class: "acard " + c.kind },
    el("h4", {}, el("a", { href: `#/market?s=${encodeURIComponent(c.symbol)}&v=${V}` }, c.base), el("span", { class: "px" }, px(c.price)),
      c.chg24h_pct == null ? null : el("span", { class: c.chg24h_pct >= 0 ? "up" : "down" }, (c.chg24h_pct > 0 ? "+" : "") + num(c.chg24h_pct, 2) + "%"),
      el("small", { class: "muted", style: "margin-left:auto" }, ago(c.updated_at_ms))),
    ...c.lines.map((l) => el("div", { class: "ln" + (l.agent === "Итог" ? " final" : "") }, el("b", {}, l.agent), el("span", {}, l.text))))));
  box.replaceChildren(el("div", { class: "tm" }, venueBar(V, null),
    el("div", { class: "muted" }, d.note), el("div", { class: "muted" }, d.news), bar,
    shown.length ? grid : empty(cards.length ? "В этой группе монет нет" : "Первый обход монет ещё идёт — решения появятся через несколько минут")));
  return null;
}
