// Global Markets — официальные ряды по классам активов, межрыночные связи, макро, новости, on-chain, арбитраж
// (/api/owner/global). Официальные данные публикуются с задержкой и не являются исполнимыми котировками.
import { el, card, chip, num, ts, table, unavailable, isBad, load, txt, launch, empty, kpi, kpis, note } from "../core.js";

let TAB = "overview";
const CLASSES = [["crypto", "Крипто"], ["precious_metals", "Металлы"], ["energy", "Энергия"], ["equities", "Акции"], ["indices", "Индексы"],
  ["forex", "Валюты"], ["fixed_income", "Облигации"], ["commodities", "Сырьё"]];
const TABS = [["overview", "Обзор"], ...CLASSES, ["scanner", "Межрыночный сканер"], ["macro", "Макро и новости"], ["onchain", "On-chain"], ["arb", "Арбитраж"]];
const STATUS_RU = { elsewhere: "в другом разделе", unavailable: "нет источника", no_data: "нет данных", insufficient_data: "мало данных", stale: "устарело", partial: "частично" };

function instTable(list) {
  return table([
    ["инструмент", (r) => el("span", {}, r.name, el("div", { class: "note" }, r.venue || ""))],
    ["значение", (r) => (r.value != null ? el("span", {}, `${num(r.value, 4)} ${r.unit || ""} `, r.status === "stale" ? chip("stale") : null) : chip(r.status)), 1],
    ["период", (r) => r.period || "—"],
    ["изменение", (r) => (r.change && r.change.value != null ? `${num(r.change.value, 2)} ${r.change.label || ""}` : "—")],
    ["природа · частота", (r) => [r.price_nature, r.frequency, r.aggregation].filter(Boolean).join(" · ") || "—"],
    ["узнали", (r) => ts(r.known_by_ms)], ["примечание", (r) => r.reason || r.publication || ""],
  ], list, "значений нет");
}
function viewClass(D, cls) {
  const m = D.markets, b = m && !isBad(m) ? m[cls] : null;
  if (!b) return [unavailable(m) || empty("нет данных по классу")];
  return [card([b.title, chip(b.status)], b.status !== "ok" ? note(b.reason || "данных пока нет") : null, b.note ? note(b.note) : null,
    b.stale ? note(`${b.stale} рядов не обновлялись источником дольше обычного`, "warn") : null, instTable(b.instruments),
    note("Индикативные и справочные значения официальных источников — не исполнимые котировки. Доходности облигаций меняются в базисных пунктах.", "mt"))];
}
function viewScanner(D, short) {
  const im = D.intermarket;
  const u = unavailable(im); if (u) return [card("Межрыночные связи", u)];
  const pairs = short ? (im.pairs || []).filter((p) => p.status === "ok").slice(0, 8) : im.pairs || [];
  return [card(["Межрыночные связи", el("span", { class: "note" }, `${ts(im.finished_ms)} · на ${im.as_of_date || "—"}`)],
    note(`BTC: ${im.btc_source || "—"} · пары: ` + Object.entries(im.status_counts || {}).map(([k, v]) => `${k} ${v}`).join(", ")),
    table([["пара", (r) => r.label], ["статус", (r) => chip(r.status)], ["частота", (r) => r.frequency || "—"], ["корреляция Пирсона", (r) => num(r.pearson, 3), 1],
      ["наблюдений", (r) => r.n ?? "—", 1], ["p-value", (r) => num(r.p_value, 4), 1], ["примечание", (r) => r.reason || (r.notes || []).join("; ")]],
    pairs, "связей с достаточными данными пока нет"),
    note(im.wording || "Корреляция не означает причинности."),
    short ? null : el("ul", {}, ...(im.limitations || []).map((n) => el("li", { class: "note" }, n))),
    short ? null : table([["сборщик", (r) => r.k], ["статус", (r) => chip(r.status)], ["значений", (r) => r.values_seen ?? "—", 1], ["причина", (r) => r.reason || ""]],
      Object.entries(im.collectors || {}).map(([k, v]) => ({ k, ...v })), "нет данных о сборщиках"))];
}
function textCard(b, title, emptyText) {
  return card([title, b && b.finished_ms ? el("span", { class: "note" }, ts(b.finished_ms)) : null],
    !b || isBad(b) ? (unavailable(b) || empty(emptyText)) : txt(b.text));
}
function viewOnchain(D) {
  const o = D.onchain;
  if (!o || isBad(o)) return [card("On-chain (Ethereum, Uniswap v3)", unavailable(o) || empty("нет данных"),
    el("div", { class: "btnrow mt" }, el("button", { onclick: () => launch("onchain_review", "On-chain обзор") }, "Запустить on-chain обзор")))];
  return [card(["On-chain (Ethereum, Uniswap v3)", chip(o.status)],
    note(`${ts(o.finished_ms)} · блоки ${o.block_range ? o.block_range.from_block + "–" + o.block_range.to_block : "—"} · атрибуция адресов: ${o.attribution || "—"}`),
    txt(o.text), (o.gaps || []).length ? el("ul", {}, ...o.gaps.map((g) => el("li", { class: "note" }, typeof g === "string" ? g : JSON.stringify(g)))) : null,
    note(o.label || ""))];
}
function viewArb(D) {
  const a = D.arbitrage;
  const run = el("button", { onclick: () => launch("arbitrage_watch", "Наблюдение арбитража") }, "Запустить наблюдение (≈2 мин)");
  if (!a || isBad(a)) return [card(["Арбитраж: наблюдение на реальных стаканах", run], unavailable(a) || empty("нет данных"))];
  return [card(["Арбитраж: наблюдение на реальных стаканах", run], note(`${ts(a.finished_ms)} · `), txt(a.text),
    el("div", { class: "h4" }, "Gemini ↔ Binance.US: расхождение верха стаканов"),
    table([["направление", (r) => r.k], ["опросов", (r) => r.polls, 1], ["медиана, б.п.", (r) => num(r.top_gap_bps_p50, 2), 1], ["максимум, б.п.", (r) => num(r.top_gap_bps_max, 2), 1]],
      Object.entries(a.directions || {}).map(([k, v]) => ({ k, ...v })), "нет опросов"),
    note(`окон с чистой выгодой: ${(a.xex_windows || {}).windows ?? "нет данных"}`),
    el("div", { class: "h4" }, "Треугольные циклы Gemini (до комиссий)"),
    table([["цикл", (r) => r.k], ["опросов", (r) => r.polls, 1], ["медиана, б.п.", (r) => num(r.gross_bps_p50, 2), 1], ["максимум, б.п.", (r) => num(r.gross_bps_max, 2), 1]],
      Object.entries(a.cycles || {}).map(([k, v]) => ({ k, ...v })), "нет опросов"),
    note(a.note || ""))];
}
function viewOverview(D) {
  const m = D.markets;
  if (!m || isBad(m)) return [card("Рынки", unavailable(m))];
  const blocks = Object.entries(m);
  const pick = blocks.flatMap(([, b]) => (b.instruments || []).filter((r) => r.value != null).slice(0, 3));
  return [
    kpis(...blocks.map(([k, b]) => kpi(b.title || k, b.status === "ok" ? (b.with_data != null ? `${b.with_data} рядов` : "нет данных") : (STATUS_RU[b.status] || b.status),
      b.status === "ok" ? (b.stale ? `${b.stale} устарели` : "официальные источники") : (b.reason || "").slice(0, 70), b.status === "ok" ? "" : "warn"))),
    card("Последние значения (до трёх по классу)", instTable(pick)),
    ...viewScanner(D, true)];
}

export async function render(box, { force, header }) {
  header.prepend(el("button", { onclick: () => launch("global_markets", "Глобальные рынки") }, "Обновить ряды (задание)"));
  let D;
  try { D = await load("/api/owner/global", 20000, force); } catch (e) { D = { status: "unavailable", reason: e.message }; }
  if (isBad(D)) { box.replaceChildren(card("Global Markets", unavailable(D))); return; }
  const tabs = el("div", { class: "tabs", role: "tablist" });
  const view = el("div", {});
  const paint = () => {
    tabs.replaceChildren(...TABS.map(([k, t]) => el("button", { class: k === TAB ? "active" : "", role: "tab", "aria-selected": k === TAB ? "true" : "false",
      onclick: () => { TAB = k; paint(); } }, t)));
    let out;
    if (TAB === "overview") out = viewOverview(D);
    else if (TAB === "scanner") out = viewScanner(D, false);
    else if (TAB === "macro") out = [el("div", { class: "g g2" }, textCard(D.macro, "Макро-бриф (официальные источники)", "макро-брифа ещё не было"),
      textCard(D.news, "Официальные новости", "новостной обзор ещё не выполнялся")),
      el("div", { class: "btnrow" }, el("button", { onclick: () => launch("macro_brief", "Макро-бриф") }, "Запустить макро-бриф"),
        el("button", { onclick: () => launch("news_scan", "Официальные новости") }, "Запустить обзор новостей"))];
    else if (TAB === "onchain") out = viewOnchain(D);
    else if (TAB === "arb") out = viewArb(D);
    else out = viewClass(D, TAB);
    view.replaceChildren(...out.filter(Boolean));
  };
  paint();
  box.replaceChildren(note(D.disclaimer || ""), tabs, view);
}
