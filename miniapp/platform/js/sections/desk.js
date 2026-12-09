// Trading Desk — контуры исполнения (internal paper, experimental, MT5 Demo, Alpaca Paper) и торговый отдел MT5:
// режим, сотрудники-алгоритмы, допуски владельца, решения с причинами, риск, ошибки. Данные — сводка с ПК владельца
// (research_summary.json, без цен и номера счёта) и учёт контуров сервера. Включение — только владельцем на ПК.
import { el, card, chip, num, usd, r3, ts, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, row, rows } from "../core.js";
import { CONTOUR_RU } from "./command.js";
import { contourState, stateLegend } from "../state.js";

const MODE_RU = { experimental: "экспериментальный", validated: "проверенный" };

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
    kpis(kpi("Режим отдела", d.mode ? MODE_RU[d.mode] || d.mode : "—", d.mode_reason || ""),
      kpi("Исполнение (решение владельца)", d.execution_setting === "on" ? "разрешено" : d.execution_setting ? "не разрешено" : "нет данных", "включается только командой владельца на ПК", d.execution_setting === "on" ? "ok" : ""),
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
    ...(m ? deskBlock(m) : [card("Торговый отдел MT5", unavailable(d.intel))]),
  );
}
