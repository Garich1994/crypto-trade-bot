// Агенты — решения по монетам: направление, вход, стоп, цель, качество и одна причина. Агенты — правила и расчёты
// сервера (без языковой модели); текст строится из последнего разбора монеты, ничего не придумывается.
// Вверху — живой статус по BTC, ETH, SOL, XRP: экран не бывает пустым, даже когда активных решений нет.
// Открытые сделки с результатом — на экране «Сделки».
// По умолчанию — Kraken: активные решения по всем монетам обхода (Топ-N); остальное — за фильтром и поиском. Карточек
// рисуется не больше PAGE, дальше — по кнопке: сто карточек сразу тормозили бы телефон.
import { el, num, ago, load, empty } from "../core.js";
import { venue, vq, venueBar, coinQuery } from "../venue.js";
import { shotBlock } from "../shot.js";

let SCOPE = null;                                    // main — основные; all — все монеты; null — по умолчанию площадки
let Q = "";
const PAGE = 20;
let STATUS = "active";                               // active — LONG, фьючерсы и «не окупает комиссию»; all — все
const SCOPES = { main: "Основные монеты", all: "Все монеты" };
const STATUSES = { active: "Активные", all: "Все решения" };
const DIR_CLS = { LONG: "up", SHORT: "down" };

// Уровни в карточках — одной строкой и одинаковой точностью: от 100 — 2 знака, от 1 — 4 знака, меньше 1 — 5 значащих.
export function lvlFmt(x) {
  const v = Number(x);
  if (x == null || x === "" || !Number.isFinite(v)) return "—";
  const a = Math.abs(v);
  const opt = a >= 100 ? { maximumFractionDigits: 2 } : a >= 1 ? { maximumFractionDigits: 4 } : { maximumSignificantDigits: 5 };
  return v.toLocaleString("ru-RU", opt);
}
const pctS = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + num(x, 2) + "%");
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));
const choice = (k, text, cur, onPick) => {
  const b = el("button", { class: "sm", "aria-pressed": String(k === cur) }, text);
  b.onclick = () => onPick(k);
  return b;
};

function card(c, V) {
  const f = c.futures;
  const lv = (k, v, cls) => el("span", {}, el("small", { class: "muted" }, k + " "), el("span", { class: "num " + (cls || "") }, lvlFmt(v)));
  return el("article", { class: "decision" },
    el("div", {}, el("a", { class: "name", href: `#/market?s=${encodeURIComponent(c.symbol)}&v=${V}` }, c.base), " ",
      el("b", { class: DIR_CLS[c.direction] || "muted" }, c.direction === "—" || !c.direction ? "ждать" : c.direction), el("small", { class: "muted" }, [c.tf ? c.tf.toUpperCase() : null, ago(c.updated_at_ms)].filter(Boolean).join(" · "))),
    el("div", {}, c.entry == null && c.stop == null ? null : el("div", { class: "lvls" }, lv("вход", c.entry), lv("стоп", c.stop, "down"), lv("цель", c.take, "up")),
      el("div", {}, c.reason || "—"),
      f && f.state !== "none" ? el("div", { class: "fstat " + f.state }, f.text) : null,
      el("small", { class: "muted" }, [c.quality ? "Качество: " + c.quality : null, c.move_text].filter(Boolean).join(" · "))));
}

// ------------------------------------------------------------------ «Живой статус анализа» (из последнего разбора)
const LEVEL = { support: "поддержка", resistance: "сопротивление" };
function liveTile(x, V) {
  const lv = x.level, sc = x.scenario;
  const line = (k, v) => el("div", { class: "ln" }, el("b", {}, k), v);
  // строка переносится только между частями: число и процент никогда не разрываются
  const parts = (...xs) => el("span", { class: "parts" }, ...xs.filter(Boolean).map((t, i) => el("span", { class: i ? "num" : "" }, t)));
  return el("article", { class: "live-tile" },
    el("h4", {}, el("a", { href: `#/market?s=${encodeURIComponent(x.symbol)}&v=${V}` }, x.base),
      el("span", { class: "px num" }, lvlFmt(x.price)),
      x.chg24h_pct == null ? null : el("span", { class: "num " + (x.chg24h_pct >= 0 ? "up" : "down") }, pctS(x.chg24h_pct))),
    line("Тренд 4H", el("span", {}, x.trend || "нет данных")),
    line("Уровень", lv ? parts(LEVEL[lv.kind] || lv.kind, lvlFmt(lv.price), pctS(lv.dist_pct))
      : el("span", { class: "muted" }, "уровней нет")),
    line("Сценарий", sc ? parts(`${sc.direction} ${sc.tf.toUpperCase()}, вход`, lvlFmt(sc.entry), pctS(sc.dist_pct))
      : el("span", { class: "muted" }, "условия стратегий не выполнены")),
    el("small", { class: "muted" }, "разбор " + ago(x.updated_at_ms)));
}

function liveBlock(live, V) {
  return el("section", {},
    live && live.length ? el("div", { class: "live-grid" }, ...live.map((x) => liveTile(x, V)))
      : empty("Первый разбор монет ещё идёт — статус появится через несколько минут"),
    el("small", { class: "muted" }, "Процент — расстояние от текущей цены до уровня 4H и до входа сценария 4H/1D. Разбор — по закрытым свечам: "
      + (V === "kraken" ? "каждый таймфрейм — после закрытия своей свечи." : "4H и 1D каждый час, 15M каждые 15 минут.")));
}

// Карточки порциями по PAGE. Поиск идёт по всем монетам площадки: полный список загружается при первом вводе.
function cardList(cards, V, emptyText, note) {
  const box = el("div", {}), search = el("input", { type: "search", placeholder: "Поиск монеты", value: Q, "aria-label": "Поиск монеты" });
  let limit = PAGE, seq = 0;
  const draw = (rows, text) => {
    const more = rows.length > limit ? el("button", { class: "sm" }, `Показать ещё ${Math.min(PAGE, rows.length - limit)} из ${rows.length - limit}`) : null;
    if (more) more.onclick = () => { limit += PAGE; draw(rows, text); };
    box.replaceChildren(rows.length ? el("div", { class: "trades" }, ...rows.slice(0, limit).map((c) => card(c, V))) : empty(text), ...(more ? [more] : []));
    note.hidden = Boolean(Q);
  };
  const run = async () => {
    const my = ++seq, q = coinQuery(Q);
    if (!q) return draw(cards, emptyText);
    try {
      const all = await load("/api/owner/terminal/agents?scope=all&status=all" + vq(V, "&"), 30000);
      if (my === seq) draw((all.cards || []).filter((c) => c.base.includes(q)), `Монеты «${q}» в списке нет`);
    } catch (e) { if (my === seq) box.replaceChildren(empty("Поиск не выполнен: " + e.message)); }
    return null;
  };
  search.oninput = () => { Q = search.value; limit = PAGE; run(); };
  run();
  return { search, box };
}

export async function render(box, { force }) {
  const V = venue(), K = V === "kraken", scope = SCOPE || (K ? "all" : "main");
  const d = await load(`/api/owner/terminal/agents?scope=${scope}&status=${STATUS}` + vq(V, "&"), 30000, force);
  const cards = d.cards || [];
  const hidden = d.hidden_count;                     // сколько решений скрыто фильтрами (сервер)
  const scopeBar = el("div", { class: "seg" },
    ...Object.entries(d.scopes || SCOPES).map(([k, t]) => choice(k, t, scope, (v) => { SCOPE = v; rerender(); })));
  const statusBar = el("div", { class: "seg" },
    ...Object.entries(STATUSES).map(([k, t]) => choice(k, t, STATUS, (v) => { STATUS = v; rerender(); })));
  const hint = hidden ? el("div", { class: "muted" }, `Скрыто фильтром: ${hidden}. Чтобы увидеть их, выберите ${K ? "" : "«Все монеты» или "}«Все решения»${K ? " или найдите монету" : ""}.`) : el("div");
  const list = cardList(cards, V, hidden ? "По выбранным фильтрам решений нет" : "Первый обход монет ещё идёт — решения появятся через несколько минут", hint);
  box.replaceChildren(el("div", { class: "tm" }, shotBlock(), venueBar(V, null), liveBlock(d.live, V),
    el("section", { class: "decisions" }, el("h2", {}, "Решения агентов"), el("div", { class: "btnrow" }, scopeBar, statusBar), list.search, hint, list.box,
      d.scan ? el("small", { class: "muted" }, d.scan) : null,
      d.futures_source ? el("small", { class: "muted" }, d.futures_source) : null,
      el("small", { class: "muted" }, d.note + " " + d.news))));
  return null;
}
