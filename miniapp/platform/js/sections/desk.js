// Trading Desk — контуры исполнения (internal paper, experimental, MT5 Demo, Alpaca Paper) и результаты владельца
// отдельными разделами, которые никогда не смешиваются: «MT5 Demo (внешняя демо-торговля)», «Alpaca Paper (внешняя
// демо-торговля)», «Alpaca Shadow (виртуально)», «MT5 Shadow (виртуально)» по версиям модели и «Исследования
// (исторические тесты)»; у каждого — позиции, итог, Win Rate, PF, доходность, просадка, итоги по стратегиям и свежесть
// данных. Данные — сводка с ПК владельца (research_summary.json, без цен и номера счёта) и учёт контуров сервера.
// Включение исполнения — только владельцем на ПК; платформа ничего не отправляет.
import { el, card, chip, num, usd, r3, ts, ago, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, row, rows } from "../core.js";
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
const pct2 = (v) => (v == null ? "—" : num(v, 2) + " %");
const signedUsd = (v) => (v == null ? "—" : (v > 0 ? "+" : "") + usd(v));
const SEC = { mt5demo: "MT5 Demo (внешняя демо-торговля)", alpPaper: "Alpaca Paper (внешняя демо-торговля)",
  alpShadow: "Alpaca Shadow (виртуально)", mt5Shadow: "MT5 Shadow (виртуально)", research: "Исследования (исторические тесты)" };

/** Свежесть данных раздела: возраст последнего обновления и метка «данные устарели» (порог — из сводки). */
function freshChip(updatedAt, staleS) {
  if (!updatedAt) return el("span", { class: "chip vac", title: "время обновления неизвестно" }, "свежесть: нет данных");
  const ms = Date.parse(updatedAt);
  const stale = !Number.isFinite(ms) || (Date.now() - ms) / 1000 > (staleS || 3600);
  return el("span", { class: "chip " + (stale ? "wait" : "ok"), title: "обновлено " + ts(updatedAt) },
    (stale ? "данные устарели · " : "обновлено ") + ago(updatedAt));
}
const secHead = (title, tag, fresh) => el("h2", { class: "sec-head" }, title, tag ? contourTag(tag) : null, fresh || null);

// ---------------------------------------------------------------- внешняя демо-торговля: позиции и результаты
function tradesBlock(d) {
  const t = d.trades;
  const head = ["Позиции и результаты MT5 Demo ", contourTag("внешний демо-счёт · деньги учебные")];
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
      kpi("Итог и просадка", t.net_usd != null ? usd(t.net_usd) : NO_TRADES, `доходность ${pctS(t.return_pct)} · макс. просадка ${t.max_drawdown_usd != null ? usd(t.max_drawdown_usd) : "—"} (${pct2(t.max_drawdown_pct)}) по закрытым сделкам`),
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

// ---------------------------------------------------------------- MT5 Shadow: виртуальные позиции по версиям модели
let shadowVer = null;                                   // выбранная владельцем версия (по умолчанию — текущая)

function shadowBody(sh, v) {
  const T = v.totals || {};
  const cols = (first) => [first, ["закрыто", (r) => r.closed_trades, 1], ["открыто", (r) => r.open_positions, 1],
    ["Win Rate", (r) => wr(r.win_rate), 1], ["PF", (r) => pf(r.profit_factor), 1], ["ожидание", (r) => (r.expectancy_r != null ? signed(r.expectancy_r) + " R" : "—"), 1],
    ["итог", (r) => signed(r.net_r) + " R", 1], ["независимых", (r) => r.effective_n, 1]];
  const old = v.current === false;
  return el("div", {},
    old ? el("div", { class: "note" }, chip("stale", "устаревшая модель, ограниченная достоверность"), " ", v.limitations || "") : (v.limitations ? note(v.limitations, "mt") : null),
    kpis(kpi("Закрыто виртуальных", T.closed_trades ? String(T.closed_trades) : NO_TRADES, `независимых наблюдений ${T.effective_n ?? "—"} · Win Rate ${wr(T.win_rate)} · PF ${pf(T.profit_factor)}`),
      kpi("Итог", T.net_r != null ? signed(T.net_r) + " R" : "—", `при риске $25 на сделку ≈ ${v.net_usd_at_25 != null ? usd(v.net_usd_at_25) : "—"} · ожидание ${T.expectancy_r != null ? signed(T.expectancy_r) + " R" : "—"}`),
      kpi("Макс. просадка", v.max_drawdown_r != null ? num(v.max_drawdown_r, 2) + " R" : "—", "по сумме R всех вариантов (варианты не независимы) · доходности в % нет: у вариантов нет капитала"),
      kpi("Открыто виртуальных", T.open_positions != null ? String(T.open_positions) : "—", `вариантов ${(v.variants || {}).n ?? "—"} · семейств ${(v.variants || {}).families ?? "—"}`)),
    el("div", { class: "g g2" },
      card("По таймфреймам", table(cols(["ТФ", (r) => r.tf]), v.by_tf, NO_TRADES, { short: true })),
      card("По сопровождению", table(cols(["вариант", (r) => POLICY_RU[r.policy] || r.policy]), v.by_policy, NO_TRADES, { short: true }))),
    card("По стратегиям (семействам)", table(cols(["семейство", (r) => r.family]), v.by_family, NO_TRADES, { short: true })),
    v.top ? card("Семейство × ТФ × сопровождение", table(cols(["строка", (r) => `${r.family} · ${r.tf} · ${POLICY_RU[r.policy] || r.policy}`]), v.top, NO_TRADES),
      note((sh.top_rule || "") + (v.rows_total != null ? ` · всего строк ${v.rows_total}` : ""), "mt")) : null);
}

function shadowBlock(sh) {
  const head = "Виртуальные позиции по версиям модели (заявок брокеру нет)";
  if (!sh) return [card(head, empty("MT5 Shadow появится после обновления выгрузки на ПК владельца."))];
  if (sh.status !== "ok") return [card(head, empty(sh.status === "no_journal" ? "Журнал Shadow на ПК не найден — виртуальных " + NO_TRADES + "." : "MT5 Shadow: нет данных (" + (sh.detail || sh.status) + ")."))];
  const vs = sh.versions && sh.versions.length ? sh.versions
    : [{ version: "—", current: true, totals: sh.totals, by_tf: sh.by_tf, by_policy: sh.by_policy, by_family: [], top: sh.top, rows_total: sh.rows_total, variants: sh.variants }];
  const cur = vs.find((v) => v.current) || vs[0];
  let chosen = vs.find((v) => v.version === shadowVer) || cur;
  const body = el("div", {}, shadowBody(sh, chosen));
  const sel = vs.length > 1 ? el("select", { "aria-label": "версия модели Shadow", onchange: (e) => {
    shadowVer = e.target.value; chosen = vs.find((v) => v.version === shadowVer) || cur; body.replaceChildren(shadowBody(sh, chosen)); } },
    ...vs.map((v) => el("option", { value: v.version, selected: v.version === chosen.version }, v.version + (v.current ? " — текущая модель" : " — устаревшая модель")))) : cur.version;
  const run = sh.runs || {};
  return [card(head,
    rows(row("Версия модели", sel),
      row("Последний проход", ts(run.last_started_at) + " · проходов сегодня " + (run.passes_today ?? "—") + (run.unfinished_today ? " · незавершённых " + run.unfinished_today : ""))),
    body, note(sh.note || "", "mt"))];
}

// ---------------------------------------------------------------- Alpaca Paper: внешний учебный счёт, только чтение
const CHECK_RU = { preflight: "предпроверка", open_with_stops: "открытие со стопом и тейком", duplicate_blocked: "дубликат заблокирован",
  restart_recovery: "восстановление после перезапуска", close_reconciled: "закрытие сверено", emergency_stop: "аварийная остановка", no_leftovers: "ничего не осталось" };

function alpacaPaperBlock(p) {
  if (!p) return [card(null, empty("Alpaca Paper появится после обновления выгрузки на ПК владельца."))];
  if (p.status && p.status !== "ok") return [card(null, empty("Alpaca Paper: нет данных (" + (p.detail || p.status) + ")."))];
  const b = p.balance || {}, h = b.history || {}, tt = p.techtest || {}, st = p.strategies || {};
  const NOBAL = { no_keys: "ключи Alpaca Paper на ПК не найдены — нет данных", unavailable: "Alpaca не ответила при последней выгрузке — нет данных",
    no_data: "нет данных (сводка счёта ещё не выгружалась)", error: "нет данных (ошибка чтения)" };
  const bal = b.status === "ok" ? kpis(
    kpi("Средства", usd(b.equity_usd), "деньги " + usd(b.cash_usd) + (b.currency ? " · " + b.currency : "")),
    kpi("Изменение за день", signedUsd(b.day_change_usd), pctS(b.day_change_pct), b.day_change_usd > 0 ? "ok" : b.day_change_usd < 0 ? "bad" : ""),
    kpi("Открытые позиции", String(b.positions_open ?? "—"), "открытых заявок " + (b.orders_open ?? "—")),
    kpi("Макс. просадка счёта", h.max_drawdown_pct != null ? pct2(h.max_drawdown_pct) : "—", h.points ? `история ${h.from} – ${h.to} · изменение ${pctS(h.return_pct)}` : "история средств недоступна"))
    : empty(NOBAL[b.status] || "нет данных");
  const techRows = tt.status === "not_run" || !tt.status ? empty("техническая проверка не проводилась") : tt.status === "error" ? empty("нет данных (" + (tt.detail || "ошибка") + ")") : el("div", {},
    rows(row("Итог", chip(tt.status === "passed" ? "ok" : "failed", (tt.status === "passed" ? "пройдена " : "не пройдена ") + `${tt.checks_ok}/${tt.checks_total}`)),
      row("Когда", ts(tt.ran_at) + (tt.symbol ? " · " + tt.symbol : "")),
      row("Технических сделок", tt.tech_trades != null ? String(tt.tech_trades) : "—"),
      row("Итог сделки проверки закрытия (валовый)", usd(tt.close_check_gross_usd)),
      row("Итог всех технических сделок по журналу (валовый)", usd(tt.tech_trades_gross_usd)),
      row("Комиссии", usd(tt.fees_usd)),
      row("Задержка открытия / закрытия", (tt.latency_open_s != null ? num(tt.latency_open_s, 1) + " с" : "—") + " / " + (tt.latency_close_s != null ? num(tt.latency_close_s, 1) + " с" : "—"))),
    el("div", { class: "mt" }, ...(tt.checks || []).map((c) => [chip(c.ok ? "ok" : "failed", CHECK_RU[c.name] || c.name), " "]).flat()),
    note(tt.note || "", "mt"));
  return [
    card(["Счёт ", contourTag("только чтение")], bal,
      note((p.execution === "enabled" ? "Исполнение Alpaca Paper включено владельцем. " : "Автоматическая торговля Alpaca не включена. ") + (p.note || ""), "mt"),
      b.positions && b.positions.length ? table([["инструмент", (x) => x.symbol], ["сторона", (x) => (x.side === "long" ? "длинная" : x.side === "short" ? "короткая" : x.side || "—")],
        ["акций", (x) => num(x.qty, 4), 1], ["стоимость", (x) => usd(x.value_usd), 1], ["нереализ.", (x) => signedUsd(x.unrealized_usd), 1]], b.positions, "", { short: true }) : null),
    el("div", { class: "g g2" },
      card("Техническая проверка исполнения", techRows),
      card("Результаты стратегий", st.status === "ok" ? el("div", {},
        kpis(kpi("Сделок", st.trades != null ? String(st.trades) : "—", "открыто " + (st.open_positions ?? "—")), kpi("Итог", usd(st.net_usd), "по закрытым сделкам стратегий")),
        table([["стратегия", (x) => x.strategy], ["сделок", (x) => x.trades, 1], ["приб. / убыт.", (x) => (x.trades ? x.wins + " / " + x.losses : "—"), 1],
          ["Win Rate", (x) => wr(x.win_rate), 1], ["PF", (x) => pf(x.profit_factor), 1], ["итог", (x) => usd(x.net_usd), 1], ["открыто", (x) => x.open_positions, 1]], st.by_strategy, NO_TRADES, { short: true }))
        : empty(st.detail || "нет данных"))),
    note(p.fees_note || "", "mt"),
  ];
}

// ---------------------------------------------------------------- Alpaca Shadow: виртуальный отдел ETF
const CAP_RU = { max_open_positions: "лимит числа позиций", max_position_pct: "лимит доли средств на позицию",
  max_position_usd: "лимит номинала позиции (USD)", integer_shares: "целые акции", stale_data: "нет свежих данных", missed: "пропущена" };
const REB_RU = { planned: "заявки ждут исполнения", executed: "исполнена", partial: "исполнена частично", no_change: "без изменений", skipped: "пропущена" };
const KIND_RU = { control: "контроль (эталон)", candidate: "кандидат" };
const TRANSFER_RU = { stop_required: "нужен стоп и тейк", risk_to_stop_undefined: "риск до стопа не определён" };
const SIDE_ALP = { buy: "покупка", sell: "продажа" };

function bookBlock(b) {
  const rb = (b.rebalances || [])[0];
  return card([(b.kind === "control" ? "Контроль · " : "Кандидат · ") + b.strategy_id + " v" + b.version + " ", contourTag("виртуально")],
    note(b.rule || ""),
    kpis(kpi("Средства книги", usd(b.equity_usd), `капитал ${usd(b.capital_usd)} · в позициях ${usd(b.exposure_usd)} (${pct2(b.exposure_pct)})`),
      kpi("Итог", signedUsd(b.net_pnl_usd), `доходность ${pctS(b.return_pct)} · реализ. ${usd(b.realized_usd)} · нереализ. ${usd(b.unrealized_usd)} · издержки ${usd(b.costs_usd)}`, b.net_pnl_usd > 0 ? "ok" : b.net_pnl_usd < 0 ? "bad" : ""),
      kpi("Макс. просадка", pct2(b.max_drawdown_pct), `оценок по закрытию ${b.marks} · последняя ${b.last_mark_session || "—"}`),
      kpi("Закрытые сделки", b.closed_trades ? String(b.closed_trades) : NO_TRADES, `Win Rate ${wr(b.win_rate)} · PF ${pf(b.profit_factor)} · у портфеля закрытий мало — главное доходность и просадка`)),
    el("div", { class: "g g2" },
      card("Открытые виртуальные позиции", table([["инструмент", (x) => x.symbol], ["акций", (x) => x.qty, 1], ["стоимость", (x) => usd(x.value_usd), 1],
        ["нереализ.", (x) => signedUsd(x.unrealized_usd), 1], ["доля", (x) => pct2(x.weight_pct), 1]], b.open_positions, "позиций нет", { short: true })),
      card("Закрытые (продажи при пересмотре)", table([["сессия", (x) => x.session], ["инструмент", (x) => x.symbol], ["акций", (x) => x.qty, 1],
        ["результат", (x) => signedUsd(x.realized_usd), 1]], (b.closed || []).slice().reverse(), NO_TRADES, { short: true }))),
    rb ? card("Последний пересмотр портфеля", rows(
      row("Решение → исполнение", `${rb.decision_session} → ${rb.fill_session || "—"} · ${REB_RU[rb.state] || rb.state}`),
      row("Виртуальные заявки", (rb.orders_detail || []).map((o) => `${SIDE_ALP[o.side] || o.side} ${o.qty} ${o.symbol}`).join(", ") || "нет"),
      row("Цель / помещается в лимиты", `${pct2(rb.wanted_pct)} средств / ${pct2(rb.deployable_pct)} средств`)),
      (rb.blockers || []).length ? el("div", { class: "mt" }, el("b", {}, "Что ограничило целевой портфель (лимиты не менялись):"),
        rows(...rb.blockers.map((x) => row(CAP_RU[x.code] || x.code, x.detail + (x.dropped ? ": " + x.dropped.join(", ") : x.symbols ? ": " + x.symbols.join(", ") : ""))))) : note("Целевой портфель помещается в лимиты владельца.", "mt"),
      table([["инструмент", (x) => x.symbol], ["вес цели", (x) => pct2(100 * x.weight), 1], ["цель", (x) => usd(x.wanted_usd, 0), 1], ["допустимо", (x) => usd(x.allowed_usd, 0), 1],
        ["акций", (x) => x.qty, 1], ["план", (x) => usd(x.planned_usd), 1]], rb.rows, "", { short: true })) : null,
    (b.canceled_recent || []).length ? card("Отменённые виртуальные заявки", table([["сессия", (x) => x.fill_session], ["инструмент", (x) => x.symbol],
      ["заявка", (x) => (SIDE_ALP[x.side] || x.side) + " " + x.qty], ["причина", (x) => x.why]], b.canceled_recent, "", { short: true })) : null);
}

// профиль CORE: портфельные модели (исследовательские модели и эталоны, не подтверждённые стратегии)
const ROLE_RU = { control: "контроль CORE", model: "исследовательская модель", comparison: "сравнение (HRP)" };
const pp = (v) => (v == null ? "—" : signed(v, 2) + " п.п.");
const alloc = (b) => (b.allocation || []).map((x) => `${x.symbol} ${num(x.weight_pct, 1)} %`).join(" · ") || "деньги";

function coreBlock(c) {
  if (!c || c.status === "not_started" || !(c.books || []).length) return card(["Профиль CORE · портфельные модели ", contourTag("виртуально")],
    empty(c && c.status === "error" ? "Профиль CORE: нет данных (" + (c.detail || c.status) + ")." : "Книги CORE появятся после первого прохода с профилем CORE."));
  const books = c.books;
  return card(["Профиль CORE · портфельные модели ", contourTag("виртуально · benchmark / managed beta experiment")],
    table([["книга", (b) => b.strategy_id + " v" + b.version], ["роль", (b) => ROLE_RU[b.role] || b.role], ["средства", (b) => usd(b.equity_usd), 1],
      ["доходность", (b) => pctS(b.return_pct), 1], ["просадка", (b) => pct2(b.max_drawdown_pct), 1], ["в бумагах", (b) => pct2(b.exposure_pct), 1],
      ["дивиденды", (b) => usd(b.dividends_usd), 1], ["издержки", (b) => usd(b.costs_usd), 1],
      ["к EW6", (b) => pp(b.vs_ew6_pp), 1], ["к 60/40", (b) => pp(b.vs_6040_pp), 1], ["оценка", (b) => b.last_mark_session || "—"]], books, "книг нет"),
    card("Распределение книг CORE (доля средств; деньги модели — в BIL)", table([["книга", (b) => b.strategy_id], ["распределение", alloc],
      ["пересмотр", (b) => (b.last_rebalance ? `${b.last_rebalance.decision_session} → ${b.last_rebalance.fill_session || "—"} · ${REB_RU[b.last_rebalance.state] || b.last_rebalance.state}` : "—")]],
      books, "", { short: true })),
    note((c.note || "") + " " + (c.comparison_note || ""), "mt"),
    note("Исторический прогон: все модели — эталоны (benchmark-worthy), активная добавка к контролю не подтверждена. Подробности — docs/CORE_PORTFOLIO.md.", "mt"));
}

function alpacaShadowBlock(s) {
  if (!s) return [card(null, empty("Alpaca Shadow появится после обновления выгрузки на ПК владельца."))];
  if (s.status === "no_journal") return [card(null, empty("Теневой отдел Alpaca ещё не запускался (задание владельца: scripts/alpaca_shadow_cycle.py --once)."))];
  if (s.status !== "ok") return [card(null, empty("Alpaca Shadow: нет данных (" + (s.detail || s.status) + ")."))];
  const run = s.runs || {}, L = s.limits || {}, books = s.books || [];
  return [
    card("Книги стратегий (виртуальные заявки; брокеру ничего не отправляется)",
      table([["стратегия", (b) => b.strategy_id + " v" + b.version], ["вид", (b) => KIND_RU[b.kind] || b.kind], ["средства", (b) => usd(b.equity_usd), 1],
        ["итог", (b) => signedUsd(b.net_pnl_usd), 1], ["доходность", (b) => pctS(b.return_pct), 1], ["просадка", (b) => pct2(b.max_drawdown_pct), 1],
        ["закрыто", (b) => b.closed_trades, 1], ["Win Rate", (b) => wr(b.win_rate), 1], ["PF", (b) => pf(b.profit_factor), 1], ["открыто", (b) => b.open_total, 1]], books, "книг нет"),
      rows(row("Последний проход", ts(run.last_started_at) + " · " + (run.last_status || "—") + " · сегодня " + (run.runs_today ?? "—") + " · ошибок за 24 ч " + (run.errors_24h ?? "—")),
        row("Последняя закрытая сессия", (run.last_session || "—") + (run.stale_symbols && run.stale_symbols.length ? " · нет свежих свечей: " + run.stale_symbols.join(", ") : "")),
        row("Лимиты владельца (без изменений)", `позиций ≤ ${L.max_open_positions ?? "—"} · номинал ≤ ${usd(L.max_position_usd, 0)} и ≤ ${L.max_position_pct ?? "—"} % средств · дневной убыток ≤ ${usd(L.max_daily_loss_usd, 0)}`)),
      note(s.note || "", "mt")),
    ...books.map(bookBlock),
    coreBlock(s.core),
    card("Перенос в Alpaca Paper — структурные ограничения исполнителя", rows(...(s.paper_transfer_blockers || []).map((x) => row(TRANSFER_RU[x.code] || x.code, x.detail))),
      note((s.costs_note || "") + ". " + (s.data_note || "") + ". В книгах с лимитами владельца дивиденды не начисляются, сплиты не обрабатываются; в профиле CORE — учитываются по корпоративным действиям Alpaca.", "mt")),
  ];
}

// ---------------------------------------------------------------- исследования: только исторические тесты
function researchBlock(m) {
  const tr = (m.trials || {}).after || m.trials || {};
  const by = Object.entries(m.by_status || {});
  return card(["Итоги исследований ", contourTag("исторические тесты · не сделки")],
    kpis(kpi("Исследований в последнем отчёте", m.studies != null ? String(m.studies) : "нет данных", "отчёт " + ts(m.generated_at)),
      kpi("Подтверждено вне выборки", Array.isArray(m.confirmed) ? String(m.confirmed.length) : "—", "статус confirmed_oos"),
      kpi("Испытаний всего", tr.total_trials_lower_bound != null ? "≥ " + tr.total_trials_lower_bound : "—", "поправка на множественные проверки")),
    by.length ? el("div", {}, ...by.map(([k, v]) => [chip(k), " " + v + " "]).flat()) : empty("отчёта исследования нет"),
    note("Расчёт на исторических котировках: не прогноз и не результат торговли. Подробности — раздел Alpha Discovery Lab.", "mt"));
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
        row("MT5 Shadow · последний проход", ts(sh.last_started_at) + (sh.passes_today != null ? ` · сегодня ${sh.passes_today}` : "") + (sh.current_version ? ` · модель ${sh.current_version}` : "")),
        row("Alpaca Shadow · последний проход", ts((a.alpaca_shadow || {}).last_started_at) + ((a.alpaca_shadow || {}).last_status ? " · " + a.alpaca_shadow.last_status : "") + ((a.alpaca_shadow || {}).errors_24h ? ` · ошибок за 24 ч ${a.alpaca_shadow.errors_24h}` : "")),
        row("Исследования · последний отчёт", ts(rs.last_report_at) + (rs.trials_total != null ? ` · испытаний ≥ ${rs.trials_total}` : "")),
        row("Гипотезы по статусам", hyp.length ? el("span", {}, ...hyp.flat()) : "—")),
      table([["пакет", (b) => b.batch], ["отчёт", (b) => ts(b.generated_at)], ["исследований", (b) => b.studies, 1],
        ["итоги", (b) => Object.entries(b.by_status || {}).map(([k, v]) => `${k}: ${v}`).join(", ") || "—"]], rs.batches, "отчётов исследования нет", { short: true })),
    note((rs.label ? rs.label + ". " : "") + (a.note || ""), "mt"));
}

function contoursLegend() {
  return card("Разделы результатов — не смешиваются", rows(
    row(SEC.mt5demo, "реальные заявки отдела на демо-счёте MT5; деньги учебные"),
    row(SEC.alpPaper, "учебный счёт Alpaca: сводка только чтением и техническая проверка; автоматическая торговля не включена"),
    row(SEC.alpShadow, "виртуальные заявки по ETF США по открытию следующей сессии; брокеру ничего не отправляется"),
    row(SEC.mt5Shadow, "виртуальные позиции по новым барам MT5 по версиям модели; заявок брокеру нет"),
    row(SEC.research, "расчёт на истории — раздел Alpha Discovery Lab; это не сделки")));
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
  const alp = (m && m.alpaca && typeof m.alpaca === "object") ? m.alpaca : {};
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
    secHead(SEC.mt5demo, "внешний демо-счёт", m ? freshChip((m.agents_activity && m.agents_activity.desk && m.agents_activity.desk.last_step) || null, 600) : null),
    ...(m ? deskBlock(m) : [card("Торговый отдел MT5", unavailable(d.intel))]),
    secHead(SEC.alpPaper, "внешний учебный счёт", alp.paper ? freshChip(alp.paper.updated_at, alp.paper.stale_after_s) : null),
    ...(m ? alpacaPaperBlock(alp.paper) : [card(null, unavailable(d.intel))]),
    secHead(SEC.alpShadow, "виртуально", alp.shadow ? freshChip(alp.shadow.updated_at, alp.shadow.stale_after_s) : null),
    ...(m ? alpacaShadowBlock(alp.shadow) : [card(null, unavailable(d.intel))]),
    secHead(SEC.mt5Shadow, "виртуально", m && m.shadow ? freshChip(m.shadow.updated_at || (m.shadow.runs || {}).last_finished_at, m.shadow.stale_after_s || 3600) : null),
    ...(m ? shadowBlock(m.shadow) : [card(null, unavailable(d.intel))]),
    secHead(SEC.research, "исторические тесты", null),
    ...(m ? [researchBlock(m), agentsBlock(m.agents_activity)] : [card(null, unavailable(d.intel))]),
  );
}
