// Portfolio & Finance — виртуальные счета владельца (учёт сервера): капитал, свободные средства, реализованный
// результат, комиссии, просадка, позиции и закрытые сделки; учётная стоимость и доходность — серверные поля
// cp-3d-finance v1.4. Нереализованный результат здесь не считается (нужна котировка). Реальных денег нет.
import { el, card, chip, num, usd, ts, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, row, rows } from "../core.js";
import { contourRows } from "./command.js";

function account(x, extra) {
  const e = extra || {};
  const cs = e.closed_stats;
  return [
    el("div", { class: "h4" }, x.label || "Виртуальный счёт", chip("ledger", "учёт ведётся")),
    kpis(kpi("Капитал", usd(x.capital_usd)), kpi("Свободные средства", usd(x.cash_usd)),
      kpi("Учётная стоимость (по цене входа)", e.book_value_usd != null ? usd(e.book_value_usd) : "нет данных", "без рыночной оценки"),
      kpi("Реализованный результат", usd(x.realized_pnl_usd), "сегодня " + usd(x.today_realized_usd)),
      kpi("Доходность (реализованная, за всё время)", e.realized_roi_pct != null ? num(e.realized_roi_pct, 3) + "%" : "нет данных"),
      kpi("Уплачено комиссий", usd(x.fees_paid_usd), x.fee_model ? `taker ${num(x.fee_model.taker * 100)}% · maker ${num(x.fee_model.maker * 100)}%` : ""),
      kpi("Макс. просадка", x.max_drawdown_pct != null ? num(x.max_drawdown_pct, 3) + "%" : "—"),
      kpi("Закрытых сделок", cs ? String(cs.n) : String((x.closed_recent || []).length), cs ? `в плюс ${cs.wins} · в минус ${cs.losses}` : "")),
    x.note ? note(x.note) : null,
    el("div", { class: "g g2" },
      card(["Открытые позиции", el("span", { class: "chip" }, `${(x.open_positions || []).length} / ${x.limits ? x.limits.max_open : "—"}`)],
        table([["позиция", (r) => r.position_id], ["стратегия", (r) => r.strategy + " v" + r.version], ["инструмент", (r) => r.symbol],
          ["кол-во", (r) => num(r.qty, 6), 1], ["цена входа", (r) => num(r.entry_price, 4), 1], ["стоимость", (r) => usd(r.cost_usd), 1], ["открыта", (r) => ts(r.opened_at)]],
        x.open_positions, "открытых позиций нет", { short: true })),
      card("Закрытые сделки (последние)", table([["инструмент", (r) => r.symbol], ["вход", (r) => num(r.entry_price, 4), 1], ["выход", (r) => num(r.exit_price, 4), 1],
        ["результат", (r) => el("span", { class: r.pnl_usd > 0 ? "up" : r.pnl_usd < 0 ? "dn" : "" }, usd(r.pnl_usd)), 1], ["закрыта", (r) => ts(r.closed_at)], ["причина", (r) => r.reason || ""]],
      x.closed_recent, "закрытых сделок нет", { short: true }))),
  ];
}

export async function render(box, { force }) {
  const d = await loadAll({ intel: "/api/owner/intel?tf=1h", fin: "/api/3d/finance" }, force);
  const paper = isBad(d.intel) ? d.intel : d.intel.paper;
  const fin = isBad(d.fin) ? null : d.fin;
  const books = fin && fin.virtual_accounts && !fin.virtual_accounts.status ? fin.virtual_accounts : {};
  const out = [];
  if (!paper || isBad(paper)) out.push(card("Виртуальные счета", unavailable(paper)));
  else for (const b of ["main", "experimental"]) if (paper[b]) out.push(card(null, ...account(paper[b], books[b])));
  box.replaceChildren(
    note("Только виртуальный учёт: реальных денег, торговых ключей и Live Trading нет. Результат виртуального счёта — не доказательство прибыльности."),
    ...out,
    el("div", { class: "g g2" },
      card("Контуры (учёт по контурам раздельный)", fin ? contourRows(fin.contours, fin) : unavailable(d.fin)),
      card("Расходы корпорации", fin ? rows(row("Итого расходов (сервер)", el("b", {}, usd(fin.costs.usd))),
        row("LLM-агентов", String(fin.staff.llm_agents)), row("Торговое разрешение агентов", fin.trading_permission === "none" ? "нет" : fin.trading_permission))
        : unavailable(d.fin),
        note("Кривая капитала по времени и рыночная оценка позиций появятся, когда сервер начнёт отдавать эти поля (предложения 3D-команды Phase 12, п. 3).", "mt"))),
  );
}
