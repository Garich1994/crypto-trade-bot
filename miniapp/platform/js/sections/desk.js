// Trading Desk — контуры исполнения (internal paper, experimental, MT5 Demo, Alpaca Paper) и торговый отдел MT5:
// режим, сотрудники-алгоритмы, допуски владельца, решения с причинами, риск, ошибки; позиции демо-счёта (открытые и
// закрытые, причины открытия и закрытия, итоги по стратегиям), отдельно — Shadow (виртуальные) и активность агентов. Данные — сводка с ПК владельца
// (research_summary.json, без цен и номера счёта) и учёт контуров сервера. Включение — только владельцем на ПК.
import { el, card, chip, num, usd, r3, ts, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, row, rows } from "../core.js";
import { CONTOUR_RU } from "./command.js";
import { contourState, stateLegend } from "../state.js";

const MODE_RU = { experimental: "экспериментальный", validated: "проверенный" };
const SIDE_RU = { buy: "лонг", sell: "шорт" };
const BASIS_RU = { broker: "по данным брокера", journal: "журнал отдела", price: "по цене закрытия", none: "" };
const POLICY_RU = { fixed_rr2: "цель 2R", fixed_rr3: "цель 3R", be1r_rr2: "безубыток после 1R, цель 2R",
  be1r_rr3: "безубыток после 1R, цель 3R", ladder_rr3: "частичная фиксация, цель 3R", atr_trail: "трейлинг по ATR" };
const NO_TRADES = "сделок пока нет";
const STEP_RU = { execute: "исполнение", observe: "наблюдение" };
// настройка отдела: владелец включает эксперимент командой activate-experimental (значение experimental_on)
const EXEC_ON = new Set(["on", "experimental_on"]);
const wr = (v) => (v == null ? "—" : (100 * v).toFixed(0) + " %");
const pf = (v) => (v == null ? "—" : Number(v).toFixed(2));
const signed = (v, d = 3) => (v == null ? "—" : (v >= 0 ? "+" : "") + Number(v).toFixed(d));
const pctS = (v) => (v == null ? "—" : signed(v, 3) + " %");
const contourTag = (label) => el("span", { class: "chip info" }, label);

// ---------------------------------------------------------------- внешняя демо-торговля: позиции и результаты
function tradesBlock(d) {
  const t = d.trades;
  const head = ["Демо-торговля у брокера (MT5 Demo) ", contourTag("внешний демо-счёт · деньги учебные")];
  if (!t) return [card(head, empty("Позиции появятся после обновления выгрузки на ПК владельца (новая версия сводки)."))];
  if (t.status && t.status !== "ok") return [card(head, empty(t.status === "no_ledger" ? "Журнал исполнения на ПК ещё не создан — " + NO_TRADES + "." : "Данные о позициях недоступны (" + (t.detail || t.status) + ")."))];
  const ps = t.positions || [];
  const opened = ps.filter((p) => p.state !== "closed");
  const closed = ps.filter((p) => p.state === "closed");
  const bm = t.by_mode || {};
  const mk = (k) => { const s = bm[k] || {}; return kpi("Итог · " + MODE_RU[k], s.trades ? usd(s.net_usd) : NO_TRADES,
    s.trades ? `закрыто ${s.trades} · прибыльных ${s.wins} / убыточных ${s.losses} · Win Rate ${wr(s.win_rate)} · PF ${pf(s.profit_factor)} · ${signed(s.net_r)} R · доходность ${pctS(s.return_pct)}` : `открыто ${s.open_positions ?? "—"}`,
    s.trades ? (s.net_usd > 0 ? "ok" : s.net_usd < 0 ? "bad" : "") : ""); };
  const base = [["режим", (p) => MODE_RU[p.mode] || p.mode || "—"], ["стратегия", (p) => (p.strategy || "—") + (p.tf ? " · " + p.tf : "")],
    ["инструмент", (p) => p.symbol], ["сторона", (p) => SIDE_RU[p.side] || p.side]];
  return [
    card(head, kpis(mk("experimental"), mk("validated"),
      kpi("Открытые позиции", String(t.open_total ?? opened.length), "закрыто всего " + (t.closed_total ?? closed.length)),
      kpi("Время", t.time_basis === "utc" ? "UTC" : "время сервера", t.time_basis === "utc" ? "сделки брокера переведены в UTC" : "модель часового пояса сервера не проверена")),
      note(t.note || ""), note("Экспериментальный режим — проверка гипотез на демо-счёте, а не доказанная прибыльность.", "mt")),
    card("Открытые позиции", table([["открыта", (p) => ts(p.opened_at)], ...base,
      ["риск", (p) => usd(p.risk_usd), 1], ["цель", (p) => (p.target_rr != null ? p.target_rr + "R" : "—"), 1],
      ["зафиксировано", (p) => (p.result_usd != null ? usd(p.result_usd) : "—"), 1], ["причина открытия", (p) => p.open_reason || "—"]], opened, "открытых позиций нет")),
    card("Закрытые сделки", table([["открыта", (p) => ts(p.opened_at)], ["закрыта", (p) => ts(p.closed_at)], ...base,
      ["риск", (p) => usd(p.risk_usd), 1], ["результат", (p) => usd(p.result_usd), 1], ["R", (p) => signed(p.result_r, 2), 1],
      ["причина закрытия", (p) => [p.close_reason || "—", p.close_basis && BASIS_RU[p.close_basis] ? el("span", { class: "mt" }, " · " + BASIS_RU[p.close_basis]) : null]],
      ["причина открытия", (p) => p.open_reason || "—"]], closed.slice(0, 100), NO_TRADES)),
    card("Результаты по стратегиям", table([["режим", (s) => MODE_RU[s.mode] || s.mode || "—"], ["стратегия", (s) => (s.strategy || "—") + (s.tf ? " · " + s.tf : "")],
      ["сделок", (s) => s.trades, 1], ["приб. / убыт.", (s) => (s.trades ? s.wins + " / " + s.losses : "—"), 1], ["Win Rate", (s) => wr(s.win_rate), 1],
      ["PF", (s) => pf(s.profit_factor), 1], ["итог", (s) => (s.trades ? usd(s.net_usd) : "—"), 1], ["R", (s) => signed(s.net_r), 1],
      ["доходность", (s) => pctS(s.return_pct), 1], ["открыто", (s) => s.open_positions, 1]], t.by_strategy, NO_TRADES)),
  ];
}

// ---------------------------------------------------------------- Shadow Trading: только виртуальные позиции
function shadowBlock(sh) {
  const head = ["Shadow Trading ", contourTag("виртуальные позиции · заявок брокеру нет")];
  if (!sh) return card(head, empty("Shadow появится после обновления выгрузки на ПК владельца."));
  if (sh.status !== "ok") return card(head, empty(sh.status === "no_journal" ? "Журнал Shadow на ПК не найден — виртуальных " + NO_TRADES + "." : "Shadow: нет данных (" + (sh.detail || sh.status) + ")."));
  const T = sh.totals || {};
  const cols = (first) => [first, ["закрыто", (r) => r.closed_trades, 1], ["открыто", (r) => r.open_positions, 1],
    ["Win Rate", (r) => wr(r.win_rate), 1], ["PF", (r) => pf(r.profit_factor), 1], ["ожидание", (r) => (r.expectancy_r != null ? signed(r.expectancy_r) + " R" : "—"), 1],
    ["независимых", (r) => r.effective_n, 1]];
  const run = sh.runs || {};
  return card(head,
    kpis(kpi("Закрыто виртуальных", T.closed_trades ? String(T.closed_trades) : NO_TRADES, `независимых наблюдений ${T.effective_n ?? "—"} · Win Rate ${wr(T.win_rate)} · PF ${pf(T.profit_factor)}`),
      kpi("Ожидание", T.expectancy_r != null ? signed(T.expectancy_r) + " R" : "—", "итог " + signed(T.net_r) + " R"),
      kpi("Открыто виртуальных", T.open_positions != null ? String(T.open_positions) : "—", "вариантов " + ((sh.variants || {}).n ?? "—")),
      kpi("Последний проход", ts(run.last_started_at), "проходов сегодня " + (run.passes_today ?? "—"))),
    note(sh.note || ""),
    el("div", { class: "g g2" },
      card("По таймфреймам", table(cols(["ТФ", (r) => r.tf]), sh.by_tf, NO_TRADES, { short: true })),
      card("По сопровождению", table(cols(["вариант", (r) => POLICY_RU[r.policy] || r.policy]), sh.by_policy, NO_TRADES, { short: true }))),
    card("Семейство × ТФ × сопровождение", table(cols(["строка", (r) => `${r.family} · ${r.tf} · ${POLICY_RU[r.policy] || r.policy}`]), sh.top, NO_TRADES),
      note((sh.top_rule || "") + (sh.rows_total != null ? ` · всего строк ${sh.rows_total}` : ""), "mt")));
}

// ---------------------------------------------------------------- активность агентов
function agentsBlock(a) {
  if (!a || a.status === "not_connected") return card("Активность агентов", empty("Появится после обновления выгрузки на ПК владельца."));
  const dk = a.desk || {}, sh = a.shadow || {}, rs = a.research || {};
  const hyp = Object.entries(rs.hypotheses_by_status || {}).map(([k, v]) => [chip(k), " " + v + " "]);
  return card("Активность агентов (программные алгоритмы)",
    el("div", { class: "g g21" },
      rows(row("Торговый отдел · последний шаг", ts(dk.last_step) + (dk.mode ? " · " + (STEP_RU[dk.mode] || dk.mode) : "")),
        row("Торговый отдел · за 24 ч", dk.decisions_24h != null ? `решений ${dk.decisions_24h} · ошибок ${dk.errors_24h}` : "—"),
        row("Торговый отдел · ошибки последнего шага", dk.cycle_errors != null ? String(dk.cycle_errors) : "—"),
        row("Shadow · последний проход", ts(sh.last_started_at) + (sh.passes_today != null ? ` · сегодня ${sh.passes_today}` : "")),
        row("Исследования · последний отчёт", ts(rs.last_report_at) + (rs.trials_total != null ? ` · испытаний ≥ ${rs.trials_total}` : "")),
        row("Гипотезы по статусам", hyp.length ? el("span", {}, ...hyp.flat()) : "—")),
      table([["пакет", (b) => b.batch], ["отчёт", (b) => ts(b.generated_at)], ["исследований", (b) => b.studies, 1],
        ["итоги", (b) => Object.entries(b.by_status || {}).map(([k, v]) => `${k}: ${v}`).join(", ") || "—"]], rs.batches, "отчётов исследования нет", { short: true })),
    note((rs.label ? rs.label + ". " : "") + (a.note || ""), "mt"));
}

function contoursLegend() {
  return card("Три контура результатов — не смешиваются", rows(
    row("Исследования", "расчёт на истории — раздел Alpha Discovery Lab; это не сделки"),
    row("Shadow Trading", "виртуальные позиции по новым барам; заявок брокеру нет"),
    row("Демо у брокера", "реальные заявки отдела на демо-счёте MT5; деньги учебные")));
}

function contourTable(cs, fin) {
  if (!Array.isArray(cs)) return unavailable(cs, "контуры");
  const ctx = { va: fin ? fin.virtual_accounts : null, mt5: fin ? fin.mt5_research : null };
  const st = (c) => contourState(c, ctx);
  return table([
    ["контур", (c) => el("b", {}, CONTOUR_RU[c.contour] || c.title || c.contour)],
    ["вид", (c) => (c.kind === "internal" ? "внутренний" : "внешний демо")],
    ["подключение", (c) => st(c).conn], ["работа", (c) => st(c).work], ["исполнение", (c) => st(c).exec],
    ["позиций", (c) => (c.open_positions ?? c.positions ?? "—"), 1], ["сделок", (c) => (c.trades ?? c.closed_trades ?? "—"), 1],
    ["капитал", (c) => (c.equity_usd != null ? usd(c.equity_usd) : "—"), 1],
    ["реальные деньги", () => chip("none", "нет")],
  ], cs, "контуров нет");
}

function deskBlock(m) {
  const d = m && m.desk;
  if (!d || d.status === "not_running" || !d.contract)
    return [card("Торговый отдел MT5", empty("Торговый отдел ещё не запускался на ПК с терминалом MT5 (или сводка не выгружена на сервер)."))];
  const perf = d.performance || {};
  const pct = (v) => (v == null ? "—" : (v >= 0 ? "+" : "") + Number(v).toFixed(3) + " %");
  const pm = (k) => { const p = perf[k] || {}; return kpi("Сделки · " + MODE_RU[k], p.trades != null ? String(p.trades) : "нет данных",
    `результат ${usd(p.net_usd)}` + (p.wins != null ? ` · прибыльных ${p.wins} / убыточных ${p.losses}` : "")
    + (p.win_rate != null ? ` · Win Rate ${(100 * p.win_rate).toFixed(0)} %` : "")
    + (p.profit_factor != null ? ` · PF ${Number(p.profit_factor).toFixed(2)}` : "")
    + ` · ожидание ${r3(p.expectancy_r)} R` + (p.return_pct !== undefined ? ` · доходность ${pct(p.return_pct)}` : "")
    + (k === "experimental" ? " · не доказанная прибыльность" : "")); };
  return [
    kpis(kpi("Режим отдела", d.mode ? MODE_RU[d.mode] || STEP_RU[d.mode] || d.mode : "—", d.mode_reason || ""),
      kpi("Исполнение (решение владельца)", EXEC_ON.has(d.execution_setting) ? "разрешено" : d.execution_setting ? "не разрешено" : "нет данных", "включается только командой владельца на ПК", EXEC_ON.has(d.execution_setting) ? "ok" : ""),
      kpi("Аварийная остановка", !d.kill_switch ? "нет данных" : d.kill_switch.engaged ? "ВКЛЮЧЕНА" : "не включена", d.kill_switch && d.kill_switch.reason ? d.kill_switch.reason : "", d.kill_switch && d.kill_switch.engaged ? "bad" : "ok"),
      kpi("Отправлено демо-заявок", d.orders_sent_total != null ? String(d.orders_sent_total) : "нет данных", "последний шаг " + (d.last_step || "—")), pm("experimental"), pm("validated")),
    note(d.note || ""),
    el("div", { class: "g g2" },
      card("Сотрудники отдела (программные алгоритмы)", table([["роль", (r) => r.title], ["решений", (r) => r.decisions, 1],
        ["исходы", (r) => Object.entries(r.by_outcome || {}).map(([k, v]) => `${k}: ${v}`).join(", ") || "—"],
        ["последнее", (r) => (r.last ? `${ts(r.last.ts_ms)} ${r.last.outcome}${r.last.code ? " [" + r.last.code + "]" : ""}` : "—")]], d.employees, "нет данных", { short: true })),
      card("Допуски владельца", table([["режим", (r) => MODE_RU[r.mode] || r.mode], ["стратегия", (r) => r.strategy + " v" + r.version], ["ТФ", (r) => r.tf],
        ["инструменты", (r) => (r.symbols || []).join(", ")], ["выдан", (r) => ts(r.granted_at)]], d.admissions, "допусков нет — сделок нет", { short: true }))),
    card("Решения: причины открытия и отказа, риск", table([["время", (r) => ts(r.ts_ms)], ["роль", (r) => r.agent], ["исход", (r) => chip(r.outcome === "open" ? "ok" : r.outcome === "blocked" ? "blocked" : "info", r.outcome)],
      ["код", (r) => r.code || ""], ["режим", (r) => MODE_RU[r.mode] || r.mode || ""], ["стратегия", (r) => r.strategy || ""], ["инструмент", (r) => r.symbol || ""],
      ["рынок", (r) => r.regime || ""], ["риск", (r) => (r.risk ? usd(r.risk.risk_usd) + " · остаток дня " + usd(r.risk.remaining_daily_budget_usd) : "")],
      ["причина", (r) => r.reason]], (d.decisions || []).slice(0, 60), "решений нет")),
    ...tradesBlock(d),
    el("div", { class: "g g2" },
      card("Предложения улучшений (применяет только владелец)", table([["вид", (r) => r.kind], ["предложение", (r) => r.text], ["статус", (r) => chip(r.status)]], d.proposals, "нет", { short: true })),
      card("Ошибки отдела", table([["время", (r) => ts(r.ts_ms)], ["этап", (r) => r.stage], ["инструмент", (r) => r.symbol || ""], ["сообщение", (r) => r.message]], d.errors, "ошибок нет", { short: true }))),
  ];
}

export async function render(box, { force }) {
  const d = await loadAll({ fin: "/api/3d/finance", intel: "/api/owner/intel?tf=1h" }, force);
  const fin = isBad(d.fin) ? null : d.fin;
  const m = isBad(d.intel) ? null : d.intel.mt5;
  const conn = m && m.connection;
  const cs = fin ? fin.contours : d.fin;
  const ext = Array.isArray(cs) ? cs.filter((c) => c.kind !== "internal") : [];
  box.replaceChildren(
    kpis(
      kpi("Сводка MT5 на сервере", m && m.status === "ok" ? "есть" : "нет", m && m.status === "ok" ? "выгружена " + ts(m.exported_at || m.generated_at) : (m && m.reason) || "сводка с ПК владельца не выгружена", m && m.status === "ok" ? "ok" : "warn"),
      kpi("Подключение MT5", conn && conn.status ? chip(conn.status) : "—", conn ? conn.detail || "демо-счёт MetaQuotes; номер счёта не показывается" : ""),
      kpi("Внешние контуры", String(ext.length), ext.map((c) => CONTOUR_RU[c.contour] || c.contour).join(" · ") + " · состояние — в таблице"),
      kpi("Live Trading", "выключен", "реальные деньги и торговые ключи запрещены", "ok")),
    el("div", { class: "g g21" }, card("Контуры исполнения", contourTable(cs, fin)),
      card("Как включается демо-исполнение", rows(
        row("MT5 Demo", "владелец на ПК: scripts/mt5_trading.py activate-experimental"),
        row("Alpaca Paper", "ключи Paper в ~/cp-private/alpaca.env + решение владельца"),
        row("Подтверждение", "полный номер демо-счёта вводит владелец"),
        row("Лимиты", "не увеличиваются; risk-gate и аварийная остановка")),
        note("Платформа не отправляет ордера и не включает исполнение: это только отображение состояния.", "mt"))),
    card("Что означают состояния", stateLegend(),
      note("Метки независимы: контур может быть подключён, но не работать, или работать без разрешения на исполнение.", "mt")),
    contoursLegend(),
    ...(m ? deskBlock(m) : [card("Торговый отдел MT5", unavailable(d.intel))]),
    ...(m ? [shadowBlock(m.shadow), agentsBlock(m.agents_activity)] : []),
  );
}
