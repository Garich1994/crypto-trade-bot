// Настройки демоторговли: выключатель, сумма сделки, лимиты (только в пределах утверждённых Safety Engine), фильтр
// комиссии, площадки и монеты. Правила демоторговли зафиксированы заранее (docs/DEMO_FORWARD_PREREG.md) и здесь не
// меняются. Лимиты одни и те же для обеих площадок, но считаются отдельно для каждой.
import { el, num, load, post, toast, invalidate, busy } from "../core.js";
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

// Виртуальные фьючерсы: профиль комиссий и таймаут лимитных заявок по умолчанию (те же настройки сервера, что в форме демо).
function futuresSettings(f) {
  if (!f || !f.settings) return el("section", { class: "card" }, el("h3", {}, "Виртуальные фьючерсы: по умолчанию"),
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
  return el("section", { class: "card form" }, el("h3", {}, "Виртуальные фьючерсы: по умолчанию"),
    el("label", {}, "Комиссии (профиль)", prof),
    el("label", {}, "Таймаут лимитной заявки, мин", tmo),
    el("small", {}, "Профиль задаёт комиссии maker и taker для новых виртуальных позиций. Таймаут — сколько минут ждать исполнения лимитной заявки по умолчанию."),
    el("div", {}, save));
}

export async function render(box, { force }) {
  const fut = load("/api/owner/terminal/futures", 15000, force).catch(() => null);
  const d = (await load("/api/owner/terminal/settings", 15000, force)).settings;
  const futCard = futuresSettings(await fut);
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
  box.replaceChildren(el("div", { class: "tm" }, autoSwitch(d.auto_exec),
    el("section", { class: "card" }, el("h3", {}, "Площадки"), el("div", { class: "rows" }, venueRow("gemini"), venueRow("alpaca")),
      el("small", { class: "muted" }, vs.alpaca ? `${vs.alpaca.fee_source}. ${vs.alpaca.fee_note}. ${vs.alpaca.exit_note}.` : "")),
    el("section", { class: "card form" }, el("h3", {}, "Деньги и лимиты"), lUsd, lOpen, lLoss,
      el("small", {}, `Верхние границы — утверждённые лимиты Safety Engine (счёт $${num(ap.capital, 0)}). Здесь их можно только уменьшить.`)),
    el("section", { class: "card form" }, el("h3", {}, "Фильтр комиссии"), ...radios,
      el("small", {}, "В режиме проверки анализа комиссия всё равно списывается со счёта; результат показывается до и после комиссий.")),
    el("section", { class: "card form" }, el("h3", {}, "Монеты демоторговли: Gemini"), el("div", { class: "checks" }, ...gChecks),
      el("small", {}, "Анализ идёт по всем монетам Gemini; сделки — только по отмеченным, если рынок не тонкий и котировка свежая.")),
    el("section", { class: "card form" }, el("h3", {}, "Монеты демоторговли: Alpaca Paper"), el("div", { class: "checks" }, ...aChecks),
      el("small", {}, "Оборот площадки Alpaca невелик: правило «тонкий рынок» (оборот меньше $25 тыс. за сутки) оставляет для сделок в основном BTC, ETH, SOL, XRP.")),
    el("div", {}, save),
    futCard,
    el("section", { class: "card" }, el("h3", {}, "Правила демоторговли (зафиксированы заранее)"),
      el("ul", {}, ...d.rules.map((r) => el("li", {}, `${r.title} · ${r.tf.toUpperCase()} · LONG`)),
        el("li", {}, "mtf15_pullback v1 · 15M · LONG (BTC, ETH, SOL — только Gemini)")),
      el("small", { class: "muted" }, "Выход: стоп или цель, иначе через 48 свечей. Изменение правил — только новой версией с новой датой начала."))));
  return null;
}
