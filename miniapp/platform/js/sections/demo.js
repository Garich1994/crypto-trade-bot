// «Сделки»: демосчёт агентов (виртуальные фьючерсы) — баланс, открытые, заявки, история; нажатие открывает график сделки.
// Ниже, в свёрнутых блоках, — сделка вручную, статистика, журнал агентов и прочие демосчета (Gemini, Alpaca Paper, R4).
// Прочие счета: позиции, сделки, результат до и после комиссий, точность сценариев.
// Gemini — виртуальный счёт контура `signals` (цены и стакан Gemini, комиссия Gemini, проскальзывание, реальных заявок
// нет). Alpaca — paper-счёт Alpaca: заявки настоящие, деньги демонстрационные, комиссия по тарифу Alpaca.
import { el, num, usd, ts, api, load, post, toast, invalidate, busy, table, empty, row, rows, fold } from "../core.js";
import { venue, vq, venueBar } from "../venue.js";

const px = (x) => (x == null ? "—" : num(x, Math.abs(x) >= 100 ? 2 : 6));
const money = (x) => (x == null ? el("span", { class: "muted" }, "—") : el("span", { class: x > 0 ? "up" : x < 0 ? "down" : "" }, usd(x)));
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));
const RULE = { trend_pullback: "Trend Pullback", breakout: "Breakout", baseline_ema_cross: "EMA-cross", range_reversal: "Range Reversal",
  mtf15_pullback: "v1 15M", manual: "вручную", trend_btc_eth_w28: "Тренд BTC/ETH (R4)" };
const ATT = { opened: "открыта", closed: "закрыта", rejected: "отклонена", cancelled: "отменена", claimed: "исполняется" };
const PST = { pending: "заявка ждёт исполнения", unknown: "сверка заявки", closing: "закрывается", closing_unknown: "сверка закрытия" };
const rule = (t) => (RULE[t.strategy] || t.strategy) + (t.tf ? " " + t.tf.toUpperCase() : "");
const coin = (s) => s.split("/")[0].replace(/USD$/, "");

export function autoSwitch(ax) {
  const btn = el("button", { class: ax.enabled ? "" : "primary" }, ax.enabled ? "Выключить автоторговлю" : "Включить автоторговлю");
  btn.disabled = Boolean(ax.locked);
  btn.onclick = () => busy(btn, async () => {
    const on = !ax.enabled;
    if (!window.confirm(on ? "Включить автоматическую демоторговлю? Gemini — виртуальные сделки; Alpaca — заявки на paper-счёте (деньги демонстрационные)."
      : "Выключить автоматическую демоторговлю? Открытые позиции продолжат закрываться по стопу и цели.")) return;
    try {
      await post("/api/owner/analysis/auto-exec", { enabled: on });
      toast(on ? "Автоторговля включена" : "Автоторговля выключена", "ok");
      invalidate("/api/owner/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  return el("div", { class: "switch card" }, el("span", {}, "Автоторговля (демо):"),
    el("span", { class: "state " + (ax.enabled ? "up" : "muted") }, ax.enabled ? "включена" : "выключена"), btn,
    el("small", { class: "muted" }, ax.text || ""));
}

function venueCloseBtn(V) {
  return (p) => {
    if (p.status && p.status !== "open") return el("small", { class: "muted" }, PST[p.status] || p.status);
    const b = el("button", { class: "sm" }, "Закрыть");
    b.onclick = () => busy(b, async () => {
      if (!window.confirm(`Закрыть демопозицию ${p.base} по рынку?`)) return;
      try {
        const r = await post("/api/owner/terminal/close", { position_id: p.position_id, venue: V });
        toast(r.pnl_usd == null ? `Заявка на закрытие ${p.base} отправлена` : `Позиция ${p.base} закрыта: ${usd(r.pnl_usd)}`,
          r.pnl_usd == null || r.pnl_usd >= 0 ? "ok" : "bad");
        invalidate("/api/owner/terminal/"); rerender();
      } catch (e) { toast(e.message, "bad"); }
    });
    return b;
  };
}

// Проверка вперёд R4: тренд BTC/ETH (docs/METHODS_R4_PREREG.md, часть B) — отдельный бюджет, решение раз в неделю.
const R4ST = { in: "в рынке", out: "вне рынка", pending: "заявка на сверке" };
const R4ACT = { open: "открыта", close: "закрыта", hold: "без изменений (в рынке)", stay_out: "без изменений (вне рынка)" };
const R4STATUS = { done: "исполнено", missed: "пропущено", pending: "ждёт исполнения" };
const pct = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + num(x * 100, 2) + "%");
function trendCard(tr, V) {
  if (!tr) return null;
  if (tr.error) return el("section", { class: "card" }, el("h3", {}, tr.title), el("div", { class: "muted" }, "Нет данных: " + tr.error));
  const close = venueCloseBtn(V);
  const coins = table([
    ["Монета", (c) => el("b", {}, c.coin)], ["Состояние", (c) => R4ST[c.state] || c.state],
    ["Доходность за 28 дней", (c) => pct(c.ret28), 1], ["Воскресенье", (c) => (c.sun_ms ? ts(c.sun_ms) : "—")],
    ["Вход", (c) => px(c.position && c.position.entry), 1], ["Сейчас", (c) => px(c.position && c.position.mark_bid), 1],
    ["До комиссий", (c) => money(c.position && c.position.gross_usd), 1], ["После", (c) => money(c.position && c.position.net_usd), 1],
    ["", (c) => (c.position ? close({ position_id: c.position.position_id, base: c.coin, status: "open" }) : "")]], tr.coins, "");
  const p = tr.pnl || {}, b = tr.bench;
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  const sg = (x) => (x == null ? "" : x > 0 ? "ok" : x < 0 ? "bad" : "");
  const res = el("div", { class: "top-kpis" },
    kp("правило: до комиссий", p.gross_usd == null ? "—" : usd(p.gross_usd), sg(p.gross_usd)),
    kp("правило: после комиссий", p.net_usd == null ? "—" : usd(p.net_usd), sg(p.net_usd)),
    kp("BTC/ETH 50/50 без изменений: до комиссий", b && b.gross_usd != null ? usd(b.gross_usd) : "—", sg(b && b.gross_usd)),
    kp("50/50: после комиссий", b && b.net_usd != null ? usd(b.net_usd) : "—", sg(b && b.net_usd)),
    kp("комиссии правила (закрытые и открытые)", p.fees_total_usd == null ? "—" : usd(p.fees_total_usd)));
  const dec = table([["Неделя", (d) => ts(d.week_ms)], ["Монета", (d) => d.coin], ["28 дней", (d) => pct(d.ret28), 1],
    ["Решение", (d) => (d.action ? R4ACT[d.action] || d.action : R4STATUS[d.status] || d.status)],
    ["Пояснение", (d) => d.detail || ""]], (tr.decisions || []).slice(0, 8), "Решений пока нет");
  const when = el("div", {}, "Последнее решение: " + (tr.last_decision_ms ? ts(tr.last_decision_ms) : "ещё не было")
    + " · следующее: " + ts(tr.next_decision_ms) + " · начало сравнения: " + (tr.start_week_ms ? ts(tr.start_week_ms) : "после первой исполненной недели"));
  return el("section", { class: "card" }, el("h3", {}, tr.title),
    el("div", { class: "r4note" }, tr.hypothesis),
    tr.configured ? null : el("div", { class: "muted" }, "Исполнение на этой площадке: " + (tr.text || "недоступно")),
    tr.auto_exec ? null : el("div", { class: "muted" }, "Автоторговля выключена: состояние считается, новые позиции правилом не открываются; выход из рынка по правилу и ручное закрытие работают."),
    coins, res, when, el("small", { class: "muted" }, tr.rule + (b ? " " + b.text + "." : "")),
    el("h4", {}, "Решения по неделям"), dec);
}

// ------------------------------------------------------------------ виртуальные фьючерсы (демо, только владелец)
// Внутренний симулятор сервера: позиции и заявки живут только в журнале, брокеру ничего не отправляется. Проверки формы
// повторяют правила сервера (signal_desk/futures.py) заранее; окончательно заявку проверяет сервер при отправке.
const FX_REFRESH_MS = 20000;
const FX_MMR = 0.005;                                    // поддерживающая маржа модели (как на сервере)
const FX_SIDE = { long: "LONG", short: "SHORT" };
export const REASON = { stop: "стоп", take: "цель", liquidation: "ликвидация", "вручную": "вручную" };
const FX_PRESET = { usd: [10, 100], pct: [1, 5, 10] };
const FX = { seq: 0, timer: 0, draft: null, ui: null, data: null, root: null, top: null, listBox: null, formBox: null, statBox: null,
  logBody: null, tab: "open" };
const FX_AUTO_STATUS = { opened: "открыто", refused: "отказ" };

const fxNum = (v) => {                                   // поле ввода → число; пусто или не число → null («нет данных»)
  const s = String(v == null ? "" : v).trim().replace(",", ".");
  const x = s === "" ? NaN : Number(s);
  return Number.isFinite(x) ? x : null;
};
const fxLiq = (side, entry, lev) => (side === "long" ? entry * (1 - 1 / lev + FX_MMR) : entry * (1 + 1 / lev - FX_MMR));
export const fxP = (x) => (x == null ? "—" : "$" + px(x));
const fxN = (x) => (x == null ? "—" : String(x));
const fxSigned = (x) => (x > 0 ? "+" : "") + usd(x);
const fxSum = (...xs) => (xs.some((x) => x == null) ? null : xs.reduce((a, b) => a + b, 0));
export const fxDate = (ms) => {
  const d = ms == null ? null : new Date(Number(ms));
  return d && Number.isFinite(d.getTime()) ? d.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—";
};
const fxTone = (x, text) => el("span", { class: x > 0 ? "up" : x < 0 ? "down" : "" }, text);
const fxPnl = (x) => (x == null ? el("span", { class: "muted" }, "—") : fxTone(x, fxSigned(x)));
// ТФ — из ключа сценария агента; стратегия — с PR #54 (у позиций, открытых раньше, её нет); ручная — «вручную»
export const strategyName = (p) => (p.strategy ? STRATEGY[p.strategy] || p.strategy : p.source === "manual" ? "вручную" : "агент");
const STRATEGY = { trend_pullback: "откат в тренде", breakout: "пробой", range_reversal: "отбой от границы" };
export const openTrade = (p) => { location.hash = "#/trade?id=" + p.position_id; };

/** Текст ошибки для владельца: общий смысл по коду HTTP и, если сервер прислал причину, сама причина. */
function fxErr(e) {
  const base = e.status === 409 ? "не открыто: проверьте параметры и лимиты" : e.status === 400 ? "проверьте параметры" : "";
  const reason = String(e.message || "").replace(/^не открыто:\s*/, "");
  const extra = reason && !/^ошибка \d+$/.test(reason) ? reason : "";
  return [base, extra].filter(Boolean).join(": ") || "действие не выполнено";
}

/** Сегментный переключатель: набор кнопок с aria-pressed; set() переставляет выбор без перерисовки. */
function fxSeg(items, current, onpick) {
  const btns = items.map(([v, text]) => el("button", { "aria-pressed": String(v === current) }, text));
  btns.forEach((b, i) => { b.onclick = () => onpick(items[i][0]); });
  return { wrap: el("div", { class: "seg" }, ...btns), set: (v) => btns.forEach((b, i) => b.setAttribute("aria-pressed", String(items[i][0] === v))) };
}

/** Проверка формы: те же правила, что на сервере; для рынка цена входа неизвестна, поэтому ликвидация и вход не считаются. */
function fxCheck() {
  const dr = FX.draft, a = (FX.data && FX.data.account) || {}, probs = [], L = dr.side === "long";
  const lev = Number(dr.leverage), sz = fxNum(dr.size);
  let margin = null, entry = null;
  if (sz == null) probs.push(dr.sizeMode === "pct" ? "введите процент от депозита" : "введите сумму входа, $");
  else if (dr.sizeMode === "pct") {
    if (!(sz > 0 && sz <= 100)) probs.push("процент от депозита: от 0 до 100");
    else if (a.equity_usd != null) margin = a.equity_usd * sz / 100;
  } else margin = sz;
  if (margin != null && margin < 1) probs.push("сумма маржи — не меньше $1");
  if (margin != null && a.free_margin_usd != null && margin > a.free_margin_usd) probs.push("маржи не хватает: свободно " + usd(a.free_margin_usd));
  if (FX.data && FX.data.quotes_ok === false) probs.push("котировки сейчас недоступны: открыть позицию нельзя");
  if (dr.entryMode === "limit") {
    entry = fxNum(dr.limit);
    if (entry == null) probs.push("введите цену лимитной заявки, $");
    else if (!(entry > 0)) probs.push("цена лимитной заявки должна быть положительной");
    const t = fxNum(dr.timeout);
    if (t == null || !Number.isInteger(t) || t < 1 || t > 1440) probs.push("таймаут заявки: целое число минут от 1 до 1440");
  }
  const liq = entry != null && entry > 0 ? fxLiq(dr.side, entry, lev) : null;
  const notional = margin != null ? margin * lev : null;
  const stop = fxNum(dr.stop), take = fxNum(dr.take);
  if (stop == null) probs.push("введите стоп-цену, $");
  else if (!(stop > 0)) probs.push("стоп: цена должна быть положительной");
  if (take == null) probs.push("введите цель, $");
  else if (!(take > 0)) probs.push("цель: цена должна быть положительной");
  if (stop != null && take != null && stop > 0 && take > 0) {
    if (entry != null && entry > 0) {
      if (L ? !(stop < entry) : !(entry < stop)) probs.push(L ? "LONG: стоп должен быть ниже входа" : "SHORT: стоп должен быть выше входа");
      if (L ? !(entry < take) : !(take < entry)) probs.push(L ? "LONG: цель должна быть выше входа" : "SHORT: цель должна быть ниже входа");
    } else if (L ? !(stop < take) : !(take < stop)) probs.push(L ? "LONG: стоп должен быть ниже цели" : "SHORT: стоп должен быть выше цели");
  }
  if (liq != null && stop != null && (L ? !(stop > liq) : !(stop < liq)))
    probs.push(`стоп должен быть ${L ? "выше" : "ниже"} цены ликвидации ${fxP(liq)}: уменьшите плечо или отодвиньте стоп`);
  return { probs, entry, liq, margin, notional };
}

function fxPaintCheck() {
  const u = FX.ui;
  if (!u) return;
  const dr = FX.draft, c = fxCheck(), est = dr.sizeMode === "pct" ? "≈ " : "";
  u.pv.entry.textContent = dr.entryMode === "limit" ? fxP(c.entry) : "по рынку";
  u.pv.liq.textContent = c.liq != null ? fxP(c.liq) : dr.entryMode === "limit" ? "—" : "станет известна после входа";
  u.pv.margin.textContent = c.margin != null ? est + usd(c.margin) : "—";
  u.pv.notional.textContent = c.notional != null ? est + usd(c.notional) : "—";
  u.probs.replaceChildren(...(c.probs.length ? c.probs.map((t) => el("div", { class: "note warn" }, t))
    : [el("small", { class: "muted" }, dr.entryMode === "market"
      ? "Поля заполнены. Цена входа по рынку известна только при исполнении: сервер проверит стоп, цель и ликвидацию."
      : "Поля заполнены. Сервер проверит заявку при отправке.")]));
}

function fxBuildForm(d) {
  const dr = FX.draft, u = {};
  const field = (cap, node) => el("div", {}, el("span", { class: "muted" }, cap), node);
  const numInput = (val, onin, attrs) => {
    const i = el("input", { type: "number", step: "any", min: "0", inputmode: "decimal", ...(attrs || {}) });
    i.value = val;
    i.oninput = () => { onin(i.value); fxPaintCheck(); };
    return i;
  };
  u.sideSeg = fxSeg([["long", "LONG — ставка на рост"], ["short", "SHORT — ставка на падение"]], dr.side, (v) => {
    dr.side = v; u.sideSeg.set(v); fxPaintCheck();
  });
  u.symbol = el("select", {}, ...(d.symbols || []).map((s) => el("option", { value: s }, s)));
  u.symbol.value = dr.symbol;
  u.symbol.onchange = () => { dr.symbol = u.symbol.value; fxPaintCheck(); };
  u.lev = el("select", {}, ...(d.leverages || []).map((x) => el("option", { value: String(x) }, x + "x")));
  u.lev.value = String(dr.leverage);
  u.lev.onchange = () => { dr.leverage = Number(u.lev.value); fxPaintCheck(); };
  u.sizeCap = el("span", {}, "");
  u.sizeIn = numInput(dr.size, (v) => { dr.size = v; });
  u.presets = el("div", { class: "btnrow" });
  const fxSizeUi = () => {
    u.sizeSeg.set(dr.sizeMode);
    u.sizeCap.textContent = dr.sizeMode === "usd" ? "Сумма входа (маржа), $" : "Процент от депозита, %";
    u.presets.replaceChildren(...FX_PRESET[dr.sizeMode].map((n) => el("button", { class: "sm", onclick: () => {
      dr.size = String(n); u.sizeIn.value = dr.size; fxPaintCheck();
    } }, dr.sizeMode === "usd" ? "$" + n : n + "%")));
  };
  u.sizeSeg = fxSeg([["usd", "Сумма в $"], ["pct", "% от депозита"]], dr.sizeMode, (v) => {
    dr.sizeMode = v; dr.size = String(FX_PRESET[v][0]); u.sizeIn.value = dr.size; fxSizeUi(); fxPaintCheck();
  });
  u.entrySeg = fxSeg([["market", "Рынок"], ["limit", "Лимит"]], dr.entryMode, (v) => {
    dr.entryMode = v; u.entrySeg.set(v); u.limitBox.hidden = v !== "limit"; fxPaintCheck();
  });
  u.limIn = numInput(dr.limit, (v) => { dr.limit = v; });
  u.tmoIn = numInput(dr.timeout, (v) => { dr.timeout = v; }, { step: "1", min: "1", max: "1440" });
  u.limitBox = el("div", {}, el("label", {}, "Цена лимита, $", u.limIn),
    el("label", {}, "Таймаут заявки, мин (по умолчанию из настроек)", u.tmoIn),
    el("small", {}, "Лимит исполняется только тогда, когда цена дошла до этого уровня; иначе заявка отменяется по таймауту."));
  u.limitBox.hidden = dr.entryMode !== "limit";
  u.stopIn = numInput(dr.stop, (v) => { dr.stop = v; });
  u.takeIn = numInput(dr.take, (v) => { dr.take = v; });
  u.pv = { entry: el("span", {}, "—"), liq: el("span", {}, "—"), margin: el("span", {}, "—"), notional: el("span", {}, "—") };
  u.probs = el("div", {});
  u.profile = el("select", {}, ...(d.profiles || []).map((p) => el("option", { value: p.key }, p.label)));
  u.profile.value = dr.profile;
  u.profile.onchange = () => fxSaveProfile(u.profile);
  u.submit = el("button", { class: "primary", onclick: () => fxOpen(u.submit) }, "Открыть");
  FX.ui = u;
  fxSizeUi();
  FX.formBox.replaceChildren(
    field("Направление", u.sideSeg.wrap),
    el("label", {}, "Монета", u.symbol),
    el("label", {}, "Плечо", u.lev),
    el("small", {}, "Плечо увеличивает и прибыль, и убыток: чем выше плечо, тем ближе цена ликвидации."),
    field("Размер входа", u.sizeSeg.wrap),
    u.presets,
    el("label", {}, u.sizeCap, u.sizeIn),
    el("small", {}, "Маржа — сумма, которую блокирует позиция. Размер с плечом = маржа × плечо. В режиме «% от депозита» маржа считается от equity по последнему обновлению."),
    field("Вход", u.entrySeg.wrap),
    u.limitBox,
    el("label", {}, "Стоп-цена, $", u.stopIn),
    el("label", {}, "Цель, $", u.takeIn),
    el("small", {}, "LONG: стоп ниже входа, цель выше входа. SHORT: цель ниже входа, стоп выше входа. Стоп должен срабатывать раньше ликвидации: для LONG — стоп выше цены ликвидации, для SHORT — стоп ниже неё."),
    field("Расчёт", rows(row("Вход", u.pv.entry), row("Цена ликвидации (модель)", u.pv.liq), row("Маржа", u.pv.margin),
      row("Размер с плечом", u.pv.notional))),
    u.probs,
    el("label", {}, "Комиссии (профиль)", u.profile),
    el("small", {}, "Выбор сохраняется сразу и применяется к новым виртуальным позициям."),
    el("div", { class: "btnrow" }, u.submit),
    el("small", { class: "muted" }, "Демо. Заявки брокеру не отправляются. Не финансовый совет."));
  fxPaintCheck();
}

function fxSaveProfile(sel) {
  const prev = FX.draft.profile;
  return busy(sel, async () => {
    try {
      await post("/api/owner/terminal/futures/settings", { profile: sel.value });
      FX.draft.profile = sel.value;
      toast("Профиль комиссий сохранён", "ok");
      await fxRefresh();
    } catch (e) { sel.value = prev; toast(fxErr(e), "bad"); }
  });
}

function fxOpen(btn) {
  const dr = FX.draft, c = fxCheck();
  if (c.probs.length) { toast("Заявка не отправлена: исправьте поля под формой", "bad"); return null; }
  const body = { symbol: dr.symbol, side: dr.side, leverage: Number(dr.leverage), size_mode: dr.sizeMode, size: fxNum(dr.size),
    stop: fxNum(dr.stop), take: fxNum(dr.take), entry_mode: dr.entryMode, profile: dr.profile };
  if (dr.entryMode === "limit") { body.limit_price = fxNum(dr.limit); body.timeout_min = fxNum(dr.timeout); }
  return busy(btn, async () => {
    try {
      const r = await post("/api/owner/terminal/futures/open", body);
      const head = `${FX_SIDE[body.side]} ${body.symbol}`;
      toast(r.status === "pending_limit"
        ? `${head}: лимитная заявка создана, исполнится при цене ${fxP(r.entry_price)}; иначе отменится по таймауту`
        : `${head}: позиция открыта, вход ${fxP(r.entry_price)}, ликвидация ${fxP(r.liq_price)}, маржа ${usd(r.margin_usd)}, размер с плечом ${usd(r.notional_usd)}`, "ok");
      await fxRefresh();
    } catch (e) { toast(fxErr(e), "bad"); }
  });
}

export function closeBtn(p) {
  const b = el("button", { class: "sm" }, "Закрыть");
  b.onclick = () => busy(b, async () => {
    if (!window.confirm(`Закрыть ${FX_SIDE[p.side]} ${p.symbol} по рынку? Это виртуальная сделка, брокеру ничего не уходит.`)) return;
    try {
      const r = await post("/api/owner/terminal/futures/close", { position_id: p.position_id });
      toast(`Позиция ${p.symbol} закрыта: результат после комиссий ${fxSigned(r.net_pnl_usd)}`, r.net_pnl_usd < 0 ? "bad" : "ok");
      invalidate("/api/owner/terminal/futures"); rerender();
    } catch (e) { toast(fxErr(e), "bad"); }
  });
  return b;
}

export function cancelBtn(p) {
  const b = el("button", { class: "sm" }, "Отменить");
  b.onclick = () => busy(b, async () => {
    if (!window.confirm(`Отменить лимитную заявку ${FX_SIDE[p.side]} ${p.symbol}? Комиссий не будет.`)) return;
    try {
      await post("/api/owner/terminal/futures/cancel", { position_id: p.position_id });
      toast("Лимитная заявка отменена", "ok");
      invalidate("/api/owner/terminal/futures"); rerender();
    } catch (e) { toast(fxErr(e), "bad"); }
  });
  return b;
}

// Где цена сейчас между стопом и целью: слева стоп, справа цель, риска на полосе — вход.
function progress(p) {
  const at = (x) => Math.max(0, Math.min(100, (x - p.stop_price) / (p.take_price - p.stop_price) * 100));
  if (p.mark == null) return el("span", { class: "track off", title: "нет котировки" });
  const e = at(p.entry_price), m = at(p.mark);
  return el("span", { class: "track", title: `стоп ${px(p.stop_price)} · вход ${px(p.entry_price)} · сейчас ${px(p.mark)} · цель ${px(p.take_price)}` },
    el("i", { class: m >= e ? "fill ok" : "fill bad", style: `left:${Math.min(e, m)}%;width:${Math.abs(m - e)}%` }), el("i", { class: "at", style: `left:${e}%` }));
}

function tradeRow(p) {
  const open = p.status === "open", closed = p.status === "closed", net = closed ? p.net_pnl_usd : p.unrealized_net_usd;
  const mid = open ? [el("span", { class: "num" }, `${px(p.entry_price)} → ${px(p.mark)}`), progress(p)]
    : closed ? [el("span", { class: "num" }, `${px(p.entry_price)} → ${px(p.exit_price)}`), el("small", { class: "muted" }, `${REASON[p.exit_reason] || p.exit_reason || "—"} · ${fxDate(p.closed_at_ms)}`)]
      : [el("span", { class: "num" }, "заявка " + px(p.limit_price)), el("small", { class: "muted" }, "до " + fxDate(p.expires_at_ms))];
  return el("div", { class: "trade", role: "link", tabindex: "0", title: "Открыть график сделки",
    onclick: (ev) => { if (!ev.target.closest("button")) openTrade(p); }, onkeydown: (ev) => { if (ev.key === "Enter" && ev.target === ev.currentTarget) openTrade(p); } },
    el("div", {}, el("b", {}, p.symbol.split("/")[0], " ", el("span", { class: p.side === "long" ? "up" : "down" }, FX_SIDE[p.side])),
      el("small", { class: "muted" }, [p.tf ? p.tf.toUpperCase() : null, strategyName(p), p.leverage + "x"].filter(Boolean).join(" · "))),
    el("div", { class: "mid" }, ...mid),
    el("div", { class: "res" }, open || closed ? el("b", { class: "num" }, fxPnl(net)) : null,
      net != null && p.margin_usd ? el("small", { class: "muted num" }, (net > 0 ? "+" : "") + num(net / p.margin_usd * 100, 1) + "%") : null),
    open ? closeBtn(p) : closed ? el("span", { class: "go" }, "›") : cancelBtn(p));
}

function fxHero(d) {
  const a = d.account || {}, auto = d.auto || {}, total = fxSum(a.realized_net_usd, a.unrealized_net_usd);
  const btn = el("button", { class: auto.enabled ? "" : "primary", onclick: (ev) => fxToggleAuto(ev.currentTarget) }, auto.enabled ? "Остановить" : "Запустить");
  return el("section", { class: "hero" },
    el("div", {}, el("small", { class: "muted" }, "Демосчёт агентов"), el("b", { class: "big num" }, usd(a.equity_usd)),
      el("div", { class: "num" }, fxPnl(total), el("span", { class: "muted" }, " за всё время · закрытые "), fxPnl(a.realized_net_usd), el("span", { class: "muted" }, " · открытые "), fxPnl(a.unrealized_net_usd))),
    el("div", { class: "agents-on" }, el("span", {}, el("span", { class: "dot " + (auto.enabled ? "ok" : "vac") }),
      auto.enabled ? " Агенты торгуют " + (auto.tfs || []).map((t) => t.toUpperCase()).join(", ") : " Агенты остановлены"), btn),
    d.quotes_source ? el("small", { class: "muted src" }, "Котировки: " + d.quotes_source + " · заявки брокеру не отправляются") : null,
    (a.unmarked || []).length || d.quotes_ok === false ? el("div", { class: "alert" }, "Нет котировок: оценка открытых сделок не обновляется, новые не открываются.") : null);
}

const TABS = [["open", "Открытые"], ["pending", "Заявки"], ["closed", "История"]];
function fxList(d) {
  const of = { open: d.open || [], pending: d.pending || [], closed: (d.closed || []).slice().sort((a, b) => b.closed_at_ms - a.closed_at_ms) };
  const none = { open: "Открытых сделок нет. Агенты ждут условий.", pending: "Заявок нет.", closed: "Закрытых сделок пока нет." };
  const rowsOf = of[FX.tab];
  return [el("div", { class: "seg" }, ...TABS.map(([k, t]) => el("button", { "aria-pressed": String(k === FX.tab), onclick: () => { FX.tab = k; FX.listBox.replaceChildren(...fxList(FX.data)); } },
    t, " ", el("span", { class: "muted num" }, String(of[k].length))))),
  rowsOf.length ? el("div", { class: "trades" }, ...rowsOf.map(tradeRow)) : empty(none[FX.tab]),
  FX.tab === "pending" ? fxEnded(d.ended || []) : null].filter(Boolean);
}

// Куда ушли заявки: истёкшие и отменённые лимитные заявки за сутки, свёрнуто.
function fxEnded(rows) {
  return fold("fx-ended", `Истёкшие и отменённые за 24 ч · ${rows.length}`, table([
    ["Время", (r) => fxDate(r.closed_at_ms)], ["Монета", (r) => r.symbol],
    ["Направление", (r) => FX_SIDE[r.side] || r.side], ["ТФ", (r) => (r.tf ? r.tf.toUpperCase() : "—")],
    ["Цена заявки", (r) => px(r.limit_price)], ["Причина", (r) => r.reason || "—"]],
  rows, "За сутки истёкших и отменённых заявок нет", { short: true }));
}

function fxStats(d) {
  const s = d.stats || {}, lim = s.limit || {};
  const sg = (x) => (x == null ? "" : x > 0 ? "ok" : x < 0 ? "bad" : "");
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  return el("div", {},
    el("div", { class: "top-kpis" },
      kp("закрытых сделок", fxN(s.closed)),
      kp("результат до комиссий", fxSigned(s.gross_usd), sg(s.gross_usd)),
      kp("комиссии", usd(s.fees_usd)),
      kp("результат после комиссий", fxSigned(s.net_usd), sg(s.net_usd)),
      kp("исполнение лимитных заявок", lim.fill_rate_pct == null ? "—" : num(lim.fill_rate_pct, 1) + "%")),
    el("div", { class: "muted" }, "Площадка: " + fxN(s.venue) + ". Внутренний симулятор: заявки брокеру не отправляются."),
    el("div", { class: "muted" }, `Лимитные заявки: всего ${fxN(lim.orders)}, исполнено ${fxN(lim.filled)}, истекло ${fxN(lim.expired)}, отменено ${fxN(lim.cancelled)}, ждут исполнения ${fxN(lim.pending)}.`));
}

function fxAutoLog(rows) {
  return table([
    ["Время", (r) => fxDate(r.at_ms)], ["Монета", (r) => r.symbol], ["ТФ", (r) => r.tf.toUpperCase()],
    ["Направление", (r) => FX_SIDE[r.side] || r.side], ["Статус", (r) => FX_AUTO_STATUS[r.status] || r.status],
    ["Пояснение", (r) => r.detail || ""]], rows || [], "Попыток пока нет", { short: true });
}

function fxToggleAuto(btn) {
  const on = Boolean(FX.data && FX.data.auto && FX.data.auto.enabled);
  return busy(btn, async () => {
    try {
      await post("/api/owner/terminal/futures/auto", { enabled: !on });
      toast(on ? "Автоторговля агентов выключена" : "Автоторговля агентов включена", "ok");
      await fxRefresh();
    } catch (e) { toast(fxErr(e), "bad"); }
  });
}

function fxPaint(d) {
  FX.data = d;
  if (!FX.draft) FX.draft = { side: "long", symbol: (d.symbols || [])[0], leverage: 1, sizeMode: "usd", size: String(FX_PRESET.usd[0]),
    entryMode: "market", limit: "", timeout: String(d.settings.timeout_min), stop: "", take: "", profile: d.settings.profile };
  if (!FX.ui) fxBuildForm(d);
  FX.top.replaceChildren(fxHero(d));
  FX.listBox.replaceChildren(...fxList(d));
  FX.statBox.replaceChildren(fxStats(d));
  FX.logBody.replaceChildren(fxAutoLog(d.auto_log));
  fxPaintCheck();
}

async function fxRefresh() {
  const my = ++FX.seq;
  try {
    const d = await api("/api/owner/terminal/futures");
    if (my === FX.seq) fxPaint(d);
  } catch (e) {
    if (my === FX.seq) FX.top.replaceChildren(el("div", { class: "alert" }, "Счёт не загружен: " + e.message));
  }
}

function fxRoot() {
  if (FX.root) return FX.root;
  FX.top = el("div", {}, empty("загрузка…"));
  FX.listBox = el("section", { class: "fx-list" });
  FX.formBox = el("div", { class: "form" }, empty("загрузка…"));
  FX.statBox = el("div", {});
  FX.logBody = el("div", {});
  FX.root = el("div", { class: "fx-panel" }, FX.top, FX.listBox,
    el("div", {}, fold("fx-manual", "Открыть сделку вручную", FX.formBox), fold("fx-stats", "Статистика и комиссии", FX.statBox),
      fold("fx-log", "Журнал агентов", FX.logBody), fold("fx-other", "Другие демосчета: Gemini, Alpaca Paper", () => otherAccounts())));
  return FX.root;
}

/** Панель живёт внутри «Демосчёта»: GET сразу и далее каждые 20 с, пока раздел открыт и вкладка видима. */
function fxMount() {
  clearInterval(FX.timer);
  FX.timer = setInterval(() => { if (document.visibilityState === "visible") fxRefresh(); }, FX_REFRESH_MS);
  fxRefresh();
  return () => { clearInterval(FX.timer); FX.timer = 0; FX.seq++; };
}

export async function render(box) {
  box.replaceChildren(el("div", { class: "tm" }, fxRoot()));
  return fxMount();
}

/** Прежние демосчета выбранной площадки: Gemini (виртуальный), Alpaca Paper и правило R4. */
async function otherAccounts() {
  const V = venue(true);
  const d = await load("/api/owner/terminal/demo" + vq(V), 30000);
  const a = d.account, t = d.totals;
  const info = (d.venues || {})[V] || {};
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  const sgn = (x) => (x > 0 ? "ok" : x < 0 ? "bad" : "");
  const br = a.broker;
  const head = V === "alpaca"
    ? [kp("paper-счёт Alpaca: средства", br ? usd(br.equity, 0) : "—"),
      kp("открытые: результат после комиссий", usd(a.unrealized_usd), sgn(a.unrealized_usd))]
    : [kp("баланс с открытыми позициями", usd(a.equity_usd, 0)), kp("свободно", usd(a.cash_usd, 0))];
  const kpis = el("div", { class: "top-kpis" }, ...head,
    kp("результат до комиссий (анализ)", usd(t.gross_usd), sgn(t.gross_usd)),
    kp("результат после комиссий (счёт)", usd(t.net_usd), sgn(t.net_usd)),
    kp("комиссии закрытых сделок", usd(t.fees_usd)),
    kp("сделок · прибыльных до комиссий", `${t.trades} · ${t.wins_gross}`),
    kp("открыто сейчас", String(d.open.length)));
  const open = table([
    ["Монета", (p) => el("b", {}, p.base)], ["Правило", rule], ["Вход", (p) => px(p.entry), 1], ["Стоп", (p) => px(p.stop), 1],
    ["Цель", (p) => px(p.take), 1], ["Сейчас", (p) => px(p.mark_bid), 1], ["Результат", (p) => money(p.unrealized_usd), 1],
    ["Открыта", (p) => ts(p.opened_at)], ["", venueCloseBtn(V)]], d.open, "Открытых позиций нет");
  const closed = table([
    ["Монета", (p) => el("b", {}, p.base)], ["Правило", rule], ["Вход", (p) => px(p.entry), 1], ["Выход", (p) => px(p.exit), 1],
    ["До комиссий", (p) => money(p.gross_usd), 1], ["Комиссии", (p) => usd(p.fees_usd), 1], ["После", (p) => money(p.net_usd), 1],
    ["R", (p) => (p.r_gross == null ? "—" : num(p.r_gross, 2)), 1], ["Закрыта", (p) => ts(p.closed_at)]],
    d.closed, "Закрытых сделок пока нет");
  const by = table([["Правило", (b) => b.name], ["Сделок", (b) => String(b.trades), 1], ["Прибыльных до комиссий", (b) => String(b.wins_gross), 1],
    ["До комиссий", (b) => money(b.gross_usd), 1], ["После", (b) => money(b.net_usd), 1]], d.by_strategy, "Сделок пока нет");
  const acc = table([
    ["Правило", (r) => RULE[r.strategy] || r.strategy], ["ТФ", (r) => r.tf.toUpperCase()], ["Направление", (r) => r.direction.toUpperCase()],
    ["Сценариев", (r) => String(r.n), 1], ["Завершено", (r) => String(r.closed), 1],
    ["Цель достигнута", (r) => (r.closed ? num((r.targets / r.closed) * 100, 0) + "%" : "—"), 1],
    ["Средний R до комиссий", (r) => (r.closed ? num(r.r_gross / r.closed, 2) : "—"), 1],
    ["после", (r) => (r.closed ? num(r.r_net / r.closed, 2) : "—"), 1]],
    (d.accuracy || []).filter((r) => r.n), "Сценариев пока нет");
  const att = table([["Время", (x) => ts(x.created_at_ms)], ["Монета", (x) => coin(x.symbol)], ["Правило", rule],
    ["Статус", (x) => ATT[x.status] || x.status], ["Пояснение", (x) => x.detail || ""]], (d.attempts || []).slice(0, 20), "Попыток пока нет");
  const venueNote = V === "alpaca" ? el("section", { class: "card" }, el("h3", {}, "Площадка Alpaca Paper"),
    el("div", {}, (info.configured ? "Исполнение: " : "Исполнение не настроено: ") + (info.text || "")),
    el("div", { class: "muted" }, info.fee_source || ""), el("div", { class: "muted" }, info.fee_note || ""),
    a.broker_error ? el("div", { class: "muted" }, a.broker_error) : null) : null;
  return el("div", { class: "tm" }, venueBar(V, d.venues, true), kpis, autoSwitch(d.auto_exec), venueNote,
    trendCard(d.trend, V),
    el("section", { class: "card" }, el("h3", {}, "Открытые позиции"), open),
    el("section", { class: "card" }, el("h3", {}, "Закрытые сделки"), closed),
    el("section", { class: "card" }, el("h3", {}, "По правилам"), by),
    el("section", { class: "card" }, el("h3", {}, "Точность анализа: все сценарии (без денег, по последующим свечам)"), acc,
      el("small", { class: "muted" }, "Сценарий завершён: достигнута цель, стоп или прошло 48 свечей. Вывод о правиле — не раньше 100 завершённых.")),
    el("section", { class: "card" }, el("h3", {}, "Попытки демосделок"), att),
    el("div", { class: "muted" }, d.note), a.unmarked && a.unmarked.length
      ? el("div", { class: "muted" }, "Без оценки по рынку (нет свежей котировки): " + a.unmarked.join(", ")) : null,
    d.open.length || d.closed.length ? null : empty("Сделок на этой площадке пока нет"));
}
