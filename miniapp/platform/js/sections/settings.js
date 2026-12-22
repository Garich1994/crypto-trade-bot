// «Настройки»: агенты (таймфреймы, плечо, размер), прочая демоторговля, отчёты корпорации, вид и выход.
// Настройки демоторговли: выключатель, сумма сделки, лимиты (только в пределах утверждённых Safety Engine), фильтр
// комиссии, площадки и монеты. Правила демоторговли зафиксированы заранее (docs/DEMO_FORWARD_PREREG.md) и здесь не
// меняются. Лимиты одни и те же для обеих площадок, но считаются отдельно для каждой.
import { el, num, load, post, toast, invalidate, busy, fold, HQ_URL } from "../core.js";
import { autoSwitch } from "./demo.js";

const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

function coinChecks(all, chosen) {
  return all.map((c) => {
    const i = el("input", { type: "checkbox", value: c });
    i.checked = chosen.includes(c);
    return el("label", {}, i, c);
  });
}
const picked = (labels) => labels.map((l) => l.querySelector("input")).filter((i) => i.checked).map((i) => i.value);

// Автоторговля агентов на виртуальных фьючерсах: таймфреймы, плечо, размер (маржа или фиксированный риск), вход,
// цель по R:R и предел ширины стопа по таймфреймам.
const LEVERAGES = [1, 2, 3, 5, 10, 15, 20];
function agentSettings(f) {
  if (!f || !f.auto) return el("section", { class: "card" }, el("h2", {}, "Агенты"), el("div", { class: "m-na" }, "настройки недоступны: счёт агентов не ответил"));
  const a = f.auto;
  const sel = (items, cur) => { const s = el("select", {}, ...items.map(([v, t]) => el("option", { value: String(v) }, t))); s.value = String(cur); return s; };
  const tfs = coinChecks(a.all_tfs, a.tfs);
  tfs.forEach((l) => { l.lastChild.textContent = l.lastChild.textContent.toUpperCase(); });
  const coins = coinChecks(a.symbols, a.coins);
  coins.forEach((l) => { l.lastChild.textContent = l.lastChild.textContent.split("/")[0]; });
  const uni = sel([["top", `Топ-${a.universe_size} Kraken по обороту`], ["list", "только выбранные"]], a.universe);
  const own = el("div", { class: "checks" }, ...coins);
  uni.onchange = () => { own.style.display = uni.value === "list" ? "" : "none"; };
  uni.onchange();
  const lev = sel((a.leverages || LEVERAGES).map((x) => [x, x + "x"]), a.leverage), mode = sel([["usd", "маржа, $"], ["pct", "маржа, % депозита"], ["risk_usd", "риск на сделку, $"], ["risk_pct", "риск на сделку, % депозита"]], a.size_mode);
  const size = el("input", { type: "number", min: "0", step: "any", value: String(a.size) });
  const entry = sel([["limit", "лимит по цене сценария"], ["market", "по рынку"]], a.entry);
  const rr = sel([[3, "1:3"], [2, "1:2"]], a.rr);
  const tg = el("input", { type: "checkbox" });
  tg.checked = !!a.tg;
  const maxOpen = el("input", { type: "number", min: "1", max: String(a.max_open_ceil), step: "1", value: String(a.max_open) });
  const stopMax = a.all_tfs.map((t) => [t, el("input", { type: "number", min: "0.1", max: "20", step: "0.1", value: String(a.stop_max[t]) })]);
  const send = (btn, body, text) => busy(btn, async () => {
    try { await post("/api/owner/terminal/futures/auto", body); toast(text, "ok"); invalidate("/api/owner/terminal/"); rerender(); } catch (e) { toast(e.message, "bad"); }
  });
  const on = el("button", { class: a.enabled ? "" : "primary" }, a.enabled ? "Остановить" : "Запустить");
  on.onclick = () => send(on, { enabled: !a.enabled }, a.enabled ? "Агенты остановлены. Открытые сделки закроются по стопу или цели" : "Агенты запущены");
  const save = el("button", { class: "primary" }, "Сохранить");
  save.onclick = () => send(save, { tfs: picked(tfs), universe: uni.value, coins: picked(coins), leverage: Number(lev.value), size_mode: mode.value, size: Number(size.value), entry: entry.value,
    rr: Number(rr.value), max_open: Number(maxOpen.value), tg: tg.checked, stop_max: Object.fromEntries(stopMax.map(([t, i]) => [t, Number(i.value)])) }, "Настройки агентов сохранены");
  return el("section", { class: "card form" },
    el("div", { class: "agents-on" }, el("h2", {}, "Агенты"), el("span", {}, el("span", { class: "dot " + (a.enabled ? "ok" : "vac") }), a.enabled ? " торгуют" : " остановлены"), on),
    el("div", {}, el("span", { class: "cap" }, "Таймфреймы"), el("div", { class: "checks" }, ...tfs)),
    el("div", {}, el("span", { class: "cap" }, "Монеты"), uni, own),
    el("div", { class: "cols" }, el("label", {}, "Плечо, не больше", lev), el("label", {}, "Размер сделки", mode), el("label", {}, "Значение", size), el("label", {}, "Вход", entry), el("label", {}, "Цель, R:R", rr),
      el("label", {}, `Макс. открытых позиций, 1–${a.max_open_ceil}`, maxOpen)),
    el("div", {}, el("span", { class: "cap" }, "Стоп не шире, % цены"),
      el("div", { class: "cols" }, ...stopMax.map(([t, i]) => el("label", {}, t.toUpperCase(), i)))),
    el("label", { class: "tgline" }, tg, "Присылать решения агентов в Telegram (одно сообщение на сценарий)"),
    el("div", {}, save),
    el("small", {}, "Только демо, LONG и SHORT. Монета со спредом шире 25 б.п. пропускается; если сценариев больше, чем свободных мест, первыми открываются монеты с меньшим спредом и большим оборотом. На монете одна сделка, вместе с заявками — не больше макс. открытых позиций" + (a.places ? ` (5M — до ${a.places["5m"]}, остальные таймфреймы — до ${a.places.other})` : "") + "; общий объём — до $" + num(a.max_open * a.max_position_usd, 0) + ", одна сделка — до $" + num(a.max_position_usd, 0) + ". При результате дня −$" + a.daily_loss_usd + " новые сделки не открываются, а открытые закрываются по своим стопам, поэтому убыток дня может быть больше. Риск на сделку: объём = риск / ширина стопа, стоп — ровно −1R, цель 1:3 — +3R (без комиссий); риск не больше $" + a.max_risk_usd + ", объём не больше лимита позиции, иначе риск меньше. Стоп шире предела или спред больше четверти расстояния до стопа — сделка не открывается. Плечо — только для виртуального симулятора; если ликвидация ближе 1,5 расстояния до стопа, плечо снижается автоматически."));
}

// Отчёты и разделы корпорации: всё, что раньше было в боковом меню.
function corporation(sections) {
  const link = (href, title, sub) => el("a", { class: "lnk", href }, el("b", {}, title), el("small", { class: "muted" }, sub));
  return el("div", { class: "links" }, ...sections.filter((s) => s.corp).map((s) => link("#/" + s.id, s.title, s.sub)),
    link(HQ_URL("lite"), "3D HQ", "Отдельная страница 3D-команды, вход тот же."), link(HQ_URL("terminal"), "Pro Terminal", "Терминал 3D-команды, вход тот же."),
    link("/tg", "Telegram Mini App", "Прежний интерфейс, совместимый режим."), link("/owner/command", "Классические панели владельца", "Прежние отчёты."));
}

// Виртуальные фьючерсы: профиль комиссий и таймаут лимитных заявок по умолчанию (те же настройки сервера, что в форме демо).
function futuresSettings(f) {
  if (!f || !f.settings) return el("section", {},
    el("div", { class: "m-na" }, "настройки недоступны: раздел виртуальных фьючерсов не ответил"));
  const s = f.settings;
  const prof = el("select", {}, ...(f.profiles || []).map((p) => el("option", { value: p.key }, p.label)));
  prof.value = s.profile;
  const tmo = el("input", { type: "number", step: "1", min: "1", max: "1440", value: String(s.timeout_min) });
  const save = el("button", { class: "primary" }, "Сохранить");
  save.onclick = () => busy(save, async () => {
    try {
      await post("/api/owner/terminal/futures/settings", { profile: prof.value, timeout_min: Number(tmo.value) });
      toast("Настройки виртуальных фьючерсов сохранены", "ok");
      invalidate("/api/owner/terminal/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  return el("section", { class: "form" },
    el("label", {}, "Комиссии (профиль)", prof),
    el("label", {}, "Таймаут лимитной заявки, мин", tmo),
    el("small", {}, "Профиль задаёт комиссии maker и taker для новых виртуальных позиций. Таймаут — сколько минут ждать исполнения лимитной заявки по умолчанию; заявка агентов живёт не дольше 4 свечей сценария (5M — 20 минут)."),
    el("div", {}, save));
}

export async function render(box, { force, sections, toggleTheme, logout, version }) {
  const fut = load("/api/owner/terminal/futures", 15000, force).catch(() => null);
  const d = (await load("/api/owner/terminal/settings", 15000, force)).settings;
  const f = await fut;
  const ap = d.approved;
  const vs = d.venues || {};
  const numIn = (label, val, max, min, hint) => {
    const i = el("input", { type: "number", step: "any", min: String(min), max: String(max), value: String(val) });
    return [el("label", {}, label, i, el("small", {}, hint)), i];
  };
  const [lUsd, iUsd] = numIn("Сумма одной демосделки, $", d.usd, ap.usd, 50, `от $50 до $${num(ap.usd, 0)}`);
  const [lOpen, iOpen] = numIn("Максимум открытых позиций (на каждой площадке)", d.max_open, ap.max_open, 1, `от 1 до ${ap.max_open}`);
  const [lLoss, iLoss] = numIn("Дневной убыток, после которого новые сделки не открываются (на каждой площадке), $", d.daily_loss,
    ap.daily_loss, 10, `от $10 до $${num(ap.daily_loss, 0)}`);
  const radios = Object.entries(d.cost_filters).map(([k, t]) => {
    const r = el("input", { type: "radio", name: "cf", value: k });
    r.checked = d.cost_filter === k;
    return el("label", { style: "display:flex;gap:8px;align-items:center" }, r,
      el("span", {}, (k === "gemini" ? "Комиссия площадки: " : "Проверка анализа: ") + t));
  });
  const gChecks = coinChecks(d.live_coins, d.coins);
  const aChecks = coinChecks(d.alpaca_all_coins || [], d.alpaca_coins || []);
  const save = el("button", { class: "primary" }, "Сохранить");
  save.onclick = () => busy(save, async () => {
    const body = { usd: Number(iUsd.value), max_open: Number(iOpen.value), daily_loss: Number(iLoss.value),
      cost_filter: (box.querySelector("input[name=cf]:checked") || {}).value, coins: picked(gChecks), alpaca_coins: picked(aChecks) };
    try {
      await post("/api/owner/terminal/settings", body);
      toast("Настройки сохранены", "ok");
      invalidate("/api/owner/terminal/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  const venueRow = (k) => {
    const v = vs[k];
    if (!v) return null;
    return el("div", { class: "row" }, el("span", {}, `${v.name} — ${v.kind}`),
      el("span", {}, `комиссия taker ${num(v.taker_pct, 2)}% · монет ${v.coins} · ` + (v.configured ? "исполнение готово" : v.text)));
  };
  const other = el("div", { class: "fx-stack" }, autoSwitch(d.auto_exec),
    el("section", { class: "card" }, el("h3", {}, "Площадки"), el("div", { class: "rows" }, venueRow("gemini"), venueRow("alpaca")),
      el("small", { class: "muted" }, vs.alpaca ? `${vs.alpaca.fee_source}. ${vs.alpaca.fee_note}. ${vs.alpaca.exit_note}.` : "")),
    el("section", { class: "card form" }, el("h3", {}, "Деньги и лимиты"), lUsd, lOpen, lLoss,
      el("small", {}, `Верхние границы — утверждённые лимиты Safety Engine (счёт $${num(ap.capital, 0)}). Здесь их можно только уменьшить.`)),
    el("section", { class: "card form" }, el("h3", {}, "Фильтр комиссии"), ...radios,
      el("small", {}, "В режиме проверки анализа комиссия всё равно списывается со счёта; результат показывается до и после комиссий.")),
    el("section", { class: "card form" }, el("h3", {}, "Монеты: Gemini"), el("div", { class: "checks" }, ...gChecks),
      el("small", {}, "Анализ идёт по всем монетам Gemini; сделки — только по отмеченным, если рынок не тонкий и котировка свежая.")),
    el("section", { class: "card form" }, el("h3", {}, "Монеты: Alpaca Paper"), el("div", { class: "checks" }, ...aChecks),
      el("small", {}, "Оборот площадки Alpaca невелик: правило «тонкий рынок» (оборот меньше $25 тыс. за сутки) оставляет для сделок в основном BTC, ETH, SOL, XRP.")),
    el("div", {}, save),
    el("section", { class: "card" }, el("h3", {}, "Правила демоторговли (зафиксированы заранее)"),
      el("ul", {}, ...d.rules.map((r) => el("li", {}, `${r.title} · ${r.tf.toUpperCase()} · LONG`)),
        el("li", {}, "mtf15_pullback v1 · 15M · LONG (BTC, ETH, SOL — только Gemini)")),
      el("small", { class: "muted" }, "Выход: стоп или цель, иначе через 48 свечей. Изменение правил — только новой версией с новой датой начала.")));
  box.replaceChildren(el("div", { class: "tm narrow" }, agentSettings(f),
    el("div", {}, fold("s-fees", "Комиссии и срок заявок агентов", futuresSettings(f)),
      fold("s-other", "Демосчета Gemini и Alpaca Paper: лимиты и монеты", other),
      fold("s-corp", "Корпорация и отчёты", corporation(sections))),
    el("div", { class: "btnrow" }, el("button", { onclick: toggleTheme }, "Сменить тему"), el("button", { onclick: logout }, "Выйти"),
      version ? el("span", { class: "muted" }, "версия " + version) : null)));
  return null;
}
