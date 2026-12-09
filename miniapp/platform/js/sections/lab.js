// Alpha Discovery Lab — Strategy Lab (реестр гипотез сервера) и исследования на истории MT5 (методология mt5-2):
// проверки вне выборки, отклонённые стратегии (хранятся навсегда), проспективное наблюдение, учёт всех испытаний.
// Статус гипотезы не даёт права торговли; результаты — исследование прошлых данных, не прогноз.
import { el, card, chip, num, usd, pct, r3, ts, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, launch } from "../core.js";

let TAB = "mt5";
const MT5_RU = { confirmed_oos: "прошла OOS → наблюдение", not_confirmed: "отклонена на OOS", insufficient_sample: "мало сделок OOS",
  rejected_in_sample: "отклонена до OOS", oos_reused: "OOS уже использован" };

function mt5View(m) {
  if (!m || m.status !== "ok") return [card("Исследования MT5", unavailable(m) || empty("сводка не выгружена"))];
  const t = m.trials || {};
  const prof = (r, k) => { const p = (r.profiles || {})[k]; return p ? `${usd(p.net_profit)} (${p.roi == null ? "—" : num(p.roi * 100, 2) + "%"}), ${p.trades}/${p.offered}` : "—"; };
  return [
    kpis(kpi("Методология", m.methodology || "—", m.generated_at ? "отчёт " + m.generated_at : ""),
      kpi("Исследований в отчёте", (m.studies != null ? String(m.studies) : "нет данных"), Object.entries(m.by_status || {}).map(([k, v]) => `${MT5_RU[k] || k}: ${v}`).join(" · ")),
      kpi("Всего испытаний (нижняя граница)", t.total_trials_lower_bound != null ? num(t.total_trials_lower_bound, 0) : "—",
        t.studies != null ? `исследований в реестре ${t.studies} · сетка IS ${t.is_grid_trials ?? "—"} · OOS ${t.oos_tests ?? "—"}` : "поправка на множественные проверки"),
      kpi("Подтверждено вне выборки", String((m.confirmed || []).length), "подтверждение ≠ доказанная прибыльность", (m.confirmed || []).length ? "ok" : ""),
      kpi("В проспективном наблюдении", String((m.forward || []).length), "новые котировки, виртуальные сделки"),
      kpi("Пропущено как уже исследованное", String((m.skipped_known || []).length), "повтор только с обоснованием")),
    note(m.note || ""),
    m.scratch ? note("ВНИМАНИЕ: временный реестр (проверка кода) — не официальный прогон.", "warn") : null,
    card("Стратегии: результаты проверок и причины решений", table([
      ["семейство", (r) => r.family], ["тип", (r) => r.type], ["ТФ", (r) => r.tf], ["итог", (r) => chip(r.status, MT5_RU[r.status] || r.status)],
      ["IS, R", (r) => r3(r.in_sample.expectancy_r), 1], ["WF, R (сделок)", (r) => `${r3(r.walk_forward.expectancy_r)} (${r.walk_forward.trades ?? "—"})`, 1],
      ["OOS, R (сделок)", (r) => `${r3(r.oos.expectancy_r)} (${r.oos.trades ?? "—"})`, 1], ["PF OOS", (r) => r3(r.oos.profit_factor), 1],
      ["p Holm", (r) => r3(r.p_holm), 1], ["профиль $50k", (r) => prof(r, "standard")], ["лимиты владельца", (r) => prof(r, "owner_caps")],
      ["причина", (r) => (r.reasons || []).join("; "), 0, "wide"]], m.results, "исследований ещё не было")),
    el("div", { class: "g g2" },
      card("Проспективное наблюдение", table([["гипотеза", (r) => r.hypothesis_id], ["семейство", (r) => r.family], ["статус", (r) => chip(r.status)],
        ["дней", (r) => `${r.days} / ${r.min_days}`, 1], ["сделок", (r) => `${r.trades} / ${r.min_trades}`, 1], ["ожидание R", (r) => r3(r.expectancy_r), 1]],
        m.forward, "нет кандидатов в наблюдении", { short: true })),
      card("Уже исследовано (база знаний)", table([["семейство · ТФ", (r) => r.key], ["прошлых исследований", (r) => r.prior, 1], ["последний итог", (r) => chip(r.last, MT5_RU[r.last] || r.last)]],
        m.skipped_known, "нет", { short: true }))),
    card("Журнал решений ролей исследования", note(m.agents_note || ""), table([["роль", (r) => r.role_ru], ["решение", (r) => r.text]], (m.journal || []).slice(-40), "нет записей", { short: true })),
  ];
}

function labView(l, ov) {
  if (!l || isBad(l)) return [card("Strategy Lab", unavailable(l))];
  const s = l.summary || {};
  const strat = ov && !isBad(ov) ? ov.strategies || [] : null;
  return [
    kpis(kpi("Проверено вне выборки", s.tested_oos != null ? String(s.tested_oos) : "нет данных"), kpi("Подтверждено", s.confirmed_oos != null ? String(s.confirmed_oos) : "нет данных"),
      kpi("Доля отклонённых", s.rejected_share == null ? "—" : num(s.rejected_share * 100, 1) + "%"),
      kpi("Активные гипотезы", String((l.active || []).length), "зарегистрированы до теста"),
      kpi("Стратегий в каталоге", strat ? String(strat.length) : "—", ov && ov.methodology ? "методология " + (ov.methodology.version || ov.methodology.name || "") : "")),
    note("По статусам: " + (Object.entries(s.by_status || {}).map(([k, v]) => `${k}: ${v}`).join(", ") || "нет")),
    el("div", { class: "g g2" },
      card("История исследований", table([["исследование", (r) => r.study_id], ["название", (r) => r.title], ["ТФ", (r) => r.tf], ["дата", (r) => ts(r.created_at)]],
        l.studies, "исследований нет", { short: true })),
      card("Активные и подтверждённые гипотезы", table([["гипотеза", (r) => r.hypothesis_id], ["стратегия", (r) => r.strategy + " v" + r.strategy_version], ["статус", (r) => chip(r.status)]],
        [...(l.confirmed || []), ...(l.active || [])], "нет — подтверждённых стратегий нет", { short: true }))),
    card(["Отклонённые стратегии", el("span", { class: "note" }, l.note || "")], table([["гипотеза", (r) => r.hypothesis_id], ["стратегия", (r) => r.strategy + " v" + r.strategy_version],
      ["статус", (r) => chip(r.status)], ["исследование", (r) => r.study_id], ["дата", (r) => ts(r.created_at)]], l.rejected, "нет")),
    strat ? card("Каталог стратегий", table([["стратегия", (r) => r.title || r.name], ["версия", (r) => r.version], ["жизненный цикл", (r) => chip(r.lifecycle)],
      ["право торговли", (r) => chip(r.trading_permission === "none" ? "none" : r.trading_permission, r.trading_permission === "none" ? "нет" : r.trading_permission)]], strat, "каталог пуст", { short: true })) : null,
  ];
}

function forwardView(f, c) {
  const series = Object.entries((c && c.series) || {}).map(([k, v]) => ({ k, ...v }));
  return [el("div", { class: "g g2" },
    card(["Сбор данных 24/7", c && c.status ? chip(c.status) : null], c && c.status ? note([c.reason, c.last_success ? "последний успешный проход " + ts(c.last_success) : "",
      c.consecutive_failures ? "сбоев подряд " + c.consecutive_failures : ""].filter(Boolean).join(" · ")) : unavailable(c),
      table([["ряд", (r) => r.k], ["состояние", (r) => chip(r.error ? "failed" : "ok")], ["начало сбора", (r) => ts(r.collection_started_at)],
        ["ожидалось за 48ч", (r) => r.expected_48h ?? "—", 1], ["пропущено", (r) => r.missing_48h ?? "—", 1]], series, "рядов нет", { short: true })),
    card("Перспективные проверки (зарегистрированы заранее)", isBad(f) ? unavailable(f) : el("div", {}, note(f.note || ""),
      table([["протокол", (r) => String(r.protocol).slice(0, 12)], ["название", (r) => r.title], ["источник", (r) => r.source], ["зарегистрирован", (r) => ts(r.registered_at)],
        ["мин. дней / сделок", (r) => `${r.min_days} / ${r.min_trades}`]], f.protocols, "зарегистрированных перспективных проверок нет", { short: true }))))];
}

export async function render(box, { force, header }) {
  header.prepend(el("button", { onclick: () => launch("trading_research", "Исследование торговой команды") }, "Запустить исследование"));
  const d = await loadAll({ intel: "/api/owner/intel?tf=1h", lab: "/api/lab/overview" }, force);
  const intel = isBad(d.intel) ? null : d.intel;
  const tabs = el("div", { class: "tabs", role: "tablist" }), view = el("div", {});
  const T = [["mt5", "Исследования MT5"], ["lab", "Strategy Lab (крипто)"], ["forward", "Наблюдение и сбор 24/7"]];
  const paint = () => {
    tabs.replaceChildren(...T.map(([k, t]) => el("button", { class: k === TAB ? "active" : "", role: "tab", onclick: () => { TAB = k; paint(); } }, t)));
    const out = !intel ? [card("Alpha Discovery Lab", unavailable(d.intel))]
      : TAB === "mt5" ? mt5View(intel.mt5) : TAB === "lab" ? labView(intel.lab, d.lab) : forwardView(intel.forward, intel.collector);
    view.replaceChildren(...out.filter(Boolean));
  };
  paint();
  box.replaceChildren(note("Исследование прошлых данных с учётом всех испытаний; не прогноз и не рекомендация. Финальная тестовая выборка повторно не используется."), tabs, view);
}
