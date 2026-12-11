// Настройки демоторговли: выключатель, сумма сделки, лимиты (только в пределах утверждённых Safety Engine), фильтр
// комиссии и монеты. Правила демоторговли зафиксированы заранее (docs/DEMO_FORWARD_PREREG.md) и здесь не меняются.
import { el, num, load, post, toast, invalidate, busy } from "../core.js";
import { autoSwitch } from "./demo.js";

const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));

export async function render(box, { force }) {
  const d = (await load("/api/owner/terminal/settings", 15000, force)).settings;
  const ap = d.approved;
  const numIn = (label, val, max, min, hint) => {
    const i = el("input", { type: "number", step: "any", min: String(min), max: String(max), value: String(val) });
    return [el("label", {}, label, i, el("small", {}, hint)), i];
  };
  const [lUsd, iUsd] = numIn("Сумма одной демосделки, $", d.usd, ap.usd, 50, `от $50 до $${num(ap.usd, 0)}`);
  const [lOpen, iOpen] = numIn("Максимум открытых позиций", d.max_open, ap.max_open, 1, `от 1 до ${ap.max_open}`);
  const [lLoss, iLoss] = numIn("Дневной убыток, после которого новые сделки не открываются, $", d.daily_loss, ap.daily_loss, 10,
    `от $10 до $${num(ap.daily_loss, 0)}`);
  const radios = Object.entries(d.cost_filters).map(([k, t]) => {
    const r = el("input", { type: "radio", name: "cf", value: k });
    r.checked = d.cost_filter === k;
    return el("label", { style: "display:flex;gap:8px;align-items:center" }, r, el("span", {}, (k === "gemini" ? "Gemini: " : "Проверка анализа: ") + t));
  });
  const checks = d.live_coins.map((c) => {
    const i = el("input", { type: "checkbox", value: c });
    i.checked = d.coins.includes(c);
    return el("label", {}, i, c);
  });
  const save = el("button", { class: "primary" }, "Сохранить");
  save.onclick = () => busy(save, async () => {
    const body = { usd: Number(iUsd.value), max_open: Number(iOpen.value), daily_loss: Number(iLoss.value),
      cost_filter: (box.querySelector("input[name=cf]:checked") || {}).value,
      coins: checks.map((l) => l.querySelector("input")).filter((i) => i.checked).map((i) => i.value) };
    try {
      await post("/api/owner/terminal/settings", body);
      toast("Настройки сохранены", "ok");
      invalidate("/api/owner/terminal/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  box.replaceChildren(el("div", { class: "tm" }, autoSwitch(d.auto_exec),
    el("section", { class: "card form" }, el("h3", {}, "Деньги и лимиты"), lUsd, lOpen, lLoss,
      el("small", {}, `Верхние границы — утверждённые лимиты Safety Engine (счёт $${num(ap.capital, 0)}). Здесь их можно только уменьшить.`)),
    el("section", { class: "card form" }, el("h3", {}, "Фильтр комиссии"), ...radios,
      el("small", {}, "В режиме проверки анализа комиссия всё равно списывается со счёта; результат показывается до и после комиссий.")),
    el("section", { class: "card form" }, el("h3", {}, "Монеты демоторговли"), el("div", { class: "checks" }, ...checks),
      el("small", {}, "Анализ идёт по всем монетам Gemini; сделки — только по отмеченным, если рынок не тонкий и котировка свежая.")),
    el("div", {}, save),
    el("section", { class: "card" }, el("h3", {}, "Правила демоторговли (зафиксированы заранее)"),
      el("ul", {}, ...d.rules.map((r) => el("li", {}, `${r.title} · ${r.tf.toUpperCase()} · LONG`)),
        el("li", {}, "mtf15_pullback v1 · 15M · LONG (BTC, ETH, SOL)")),
      el("small", { class: "muted" }, "Выход: стоп или цель, иначе через 48 свечей. Изменение правил — только новой версией с новой датой начала."))));
  return null;
}
