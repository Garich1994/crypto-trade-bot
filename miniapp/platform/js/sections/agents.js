// Агенты — решения по монетам: направление, вход, стоп, цель, качество и одна причина. Агенты — правила и расчёты
// сервера (без языковой модели); текст строится из последнего разбора монеты, ничего не придумывается.
// Вверху — «Сейчас в работе» (открытые позиции виртуальных фьючерсов с результатом, обновление каждые 20 с) и
// «Живой статус анализа» по BTC, ETH, SOL, XRP: экран не бывает пустым, даже когда активных решений нет.
// По умолчанию — основные монеты и только активные решения; остальное — за фильтром.
import { el, num, usd, ago, api, load, empty } from "../core.js";
import { venue, vq, venueBar } from "../venue.js";
import { openTrade } from "./market.js";

let SCOPE = "main";                                  // main — BTC, ETH, SOL, XRP; all — все монеты площадки
let STATUS = "active";                               // active — LONG, фьючерсы и «не окупает комиссию»; all — все
const SCOPES = { main: "Основные: BTC, ETH, SOL, XRP", all: "Все монеты" };
const STATUSES = { active: "Активные решения", all: "Все решения" };
const DIR_CLS = { LONG: "up", SHORT: "down" };
const WORK_REFRESH_MS = 20000;
const WORK = { timer: 0, seq: 0, box: null };
const RULE = { trend_pullback: "Trend Pullback", breakout: "Breakout", range_reversal: "Range Reversal" };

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
const kp = (label, val, cls) => el("div", { class: "kp lv " + (cls || ""), title: label + ": " + val }, el("b", {}, val),
  el("span", {}, label));

function card(c, V) {
  const where = [c.tf ? c.tf.toUpperCase() : null, c.entry_mode && c.entry_mode !== "—" ? "вход: " + c.entry_mode : null]
    .filter(Boolean).join(" · ");
  const f = c.futures;
  return el("article", { class: "acard " + c.kind },
    el("h4", {}, el("a", { href: `#/market?s=${encodeURIComponent(c.symbol)}&v=${V}` }, c.base), el("span", { class: "px num" }, lvlFmt(c.price)),
      c.chg24h_pct == null ? null : el("span", { class: "num " + (c.chg24h_pct >= 0 ? "up" : "down") }, pctS(c.chg24h_pct)),
      el("small", { class: "muted", style: "margin-left:auto" }, ago(c.updated_at_ms))),
    el("div", { class: "tfs" }, el("span", { class: "chip " + (DIR_CLS[c.direction] || "muted") }, c.direction || "—"),
      el("span", { class: "muted" }, where || "—")),
    el("div", { class: "lvls" }, kp("Вход", lvlFmt(c.entry)), kp("Стоп", lvlFmt(c.stop), "bad"), kp("Цель", lvlFmt(c.take), "ok")),
    c.move_text ? el("div", { class: "num", title: "Расчёт: уровни сценария и комиссии выбранного профиля" }, c.move_text) : null,
    f ? el("div", { class: "fstat " + f.state }, el("b", {}, "Фьючерсы: "), f.text) : null,
    el("div", { class: "muted" }, "Качество: " + (c.quality || "—")),
    el("div", {}, c.reason || "—"));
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
  return el("section", { class: "card" }, el("h3", {}, "Живой статус анализа"),
    live && live.length ? el("div", { class: "live-grid" }, ...live.map((x) => liveTile(x, V)))
      : empty("Первый разбор монет ещё идёт — статус появится через несколько минут"),
    el("small", { class: "muted" }, "Процент — расстояние от текущей цены до уровня 4H и до входа сценария 4H/1D. Разбор — по закрытым свечам, каждый час."));
}

// ------------------------------------------------------------------ «Сейчас в работе»: позиции виртуальных фьючерсов
function workItem(p) {
  const pend = p.status === "pending_limit";
  return el("div", { class: "work-item" },
    el("b", {}, p.symbol.split("/")[0]),
    el("span", { class: "chip " + (p.side === "long" ? "ok" : "bad") }, p.side === "long" ? "LONG" : "SHORT"),
    el("span", { class: "muted" }, [p.tf ? p.tf.toUpperCase() : null, p.strategy ? RULE[p.strategy] || p.strategy : p.source === "manual" ? "вручную" : null,
      p.leverage + "x"].filter(Boolean).join(" · ")),
    pend ? el("span", { class: "muted num" }, "лимит " + lvlFmt(p.limit_price))
      : el("span", { class: "num " + (p.unrealized_net_usd > 0 ? "up" : p.unrealized_net_usd < 0 ? "down" : "") },
        p.unrealized_net_usd == null ? "нет котировки" : (p.unrealized_net_usd > 0 ? "+" : "") + usd(p.unrealized_net_usd) + " · " + pctS(p.roi_pct)),
    el("button", { class: "sm", onclick: () => openTrade(p) }, "График"));
}

function paintWork(d) {
  const items = [...(d.open || []), ...(d.pending || [])];
  const a = d.account || {};
  const head = el("div", { class: "work-head" }, el("h3", {}, "Сейчас в работе"),
    el("span", { class: "muted" }, `виртуальные фьючерсы · открыто ${(d.open || []).length}` + ((d.pending || []).length ? `, заявок ${d.pending.length}` : "")
      + (a.unrealized_net_usd == null ? "" : " · результат открытых после комиссий ") ),
    a.unrealized_net_usd == null ? null : el("b", { class: "num " + (a.unrealized_net_usd > 0 ? "up" : a.unrealized_net_usd < 0 ? "down" : "") },
      (a.unrealized_net_usd > 0 ? "+" : "") + usd(a.unrealized_net_usd)),
    el("small", { class: "muted", style: "margin-left:auto" }, "обновлено " + new Date().toLocaleTimeString("ru-RU")));
  WORK.box.replaceChildren(...[head, items.length ? el("div", { class: "work-list" }, ...items.map(workItem))
    : el("div", { class: "muted" }, (d.auto || {}).enabled ? "Открытых позиций нет: агенты ждут условий по сценариям 15M, 4H и 1D."
      : "Открытых позиций нет. Автоторговля фьючерсами выключена — включается на экране «Демосчёт»."),
    d.quotes_ok === false ? el("div", { class: "note warn" }, "Котировки сейчас недоступны: результат открытых позиций не обновляется.") : null]
    .filter(Boolean));
}

async function refreshWork() {
  const my = ++WORK.seq;
  try {
    const d = await api("/api/owner/terminal/futures");
    if (my === WORK.seq && WORK.box) paintWork(d);
  } catch (e) {
    if (my === WORK.seq && WORK.box) WORK.box.replaceChildren(el("h3", {}, "Сейчас в работе"), el("div", { class: "note warn" }, "Позиции не загружены: " + e.message));
  }
}

function mountWork() {
  clearInterval(WORK.timer);
  WORK.box = el("section", { class: "card work" }, el("h3", {}, "Сейчас в работе"), el("div", { class: "muted" }, "загрузка…"));
  WORK.timer = setInterval(() => { if (document.visibilityState === "visible") refreshWork(); }, WORK_REFRESH_MS);
  refreshWork();
  return WORK.box;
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
  box.replaceChildren(el("div", { class: "tm" }, venueBar(V, null), mountWork(), liveBlock(d.live, V),
    el("section", { class: "card" }, el("h3", {}, "Решения агентов"),
      el("div", { class: "muted" }, d.note), el("div", { class: "muted" }, d.news), scopeBar, statusBar, hint,
      cards.length ? el("div", { class: "acards" }, ...cards.map((c) => card(c, V)))
        : empty(hidden ? "По выбранным фильтрам решений нет" : "Первый обход монет ещё идёт — решения появятся через несколько минут"))));
  return () => { clearInterval(WORK.timer); WORK.timer = 0; WORK.seq++; WORK.box = null; };
}
