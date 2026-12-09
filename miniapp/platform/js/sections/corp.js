// Corporate Intelligence — сотрудники по отделам, текущие и завершённые задачи, передачи результатов, отчёты отделов,
// живой поток и история событий. Все состояния вычислены сервером из журнала событий; сотрудники — алгоритмы и службы.
import { el, card, chip, num, ts, ago, table, unavailable, isBad, loadAll, api, empty, kpi, kpis, note, txt, toast } from "../core.js";
import { liveFeed, EVENT_RU } from "../live.js";
import { kindRu } from "./command.js";

async function openReport(wid, slot) {
  try {
    const j = await api(`/api/corp/workflows/${encodeURIComponent(wid)}`);
    const tasks = j.workflow.tasks || [];
    const t = tasks.find((x) => x.result && x.result.text) || {};
    slot.replaceChildren(card(["Отчёт " + kindRu(j.workflow.kind), el("span", { class: "note" }, wid + " · " + ts(j.workflow.finished_ms))],
      txt(t.result ? t.result.text : "Отчёт не сформирован."),
      table([["задача", (x) => x.name], ["сотрудник", (x) => x.agent_id], ["статус", (x) => chip(x.status)], ["ошибка", (x) => (x.error ? x.error.message || x.error.code : "")]], tasks, "задач нет", { short: true })));
    slot.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) { toast("Отчёт не открыт: " + e.message, "bad"); }
}

export async function render(box, { force }) {
  const d = await loadAll({ agents: "/api/agents", ov: "/api/corp/overview", intel: "/api/owner/intel?tf=1h", glob: "/api/owner/global" }, force);
  const agents = isBad(d.agents) ? null : d.agents.agents || [];
  const ov = isBad(d.ov) ? null : d.ov;
  const names = Object.fromEntries((agents || []).map((a) => [a.agent_id, a.display_name]));
  const deps = {};
  for (const a of agents || []) (deps[a.department_name] = deps[a.department_name] || []).push(a);
  const tasks = ov ? ov.queue.tasks || [] : [];
  const cur = tasks.filter((t) => ["queued", "running", "pending", "awaiting_approval"].includes(t.status));
  const done = tasks.filter((t) => ["succeeded", "skipped", "cancelled"].includes(t.status));
  const feed = el("div", {}), state = el("span", { class: "chip" }, "…");
  const reportSlot = el("div", {});
  const intel = isBad(d.intel) ? null : d.intel, glob = isBad(d.glob) ? null : d.glob;
  const textCard = (title, b, emptyText) => card([title, b && b.finished_ms ? el("span", { class: "note" }, ts(b.finished_ms)) : null],
    !b ? empty(emptyText) : isBad(b) ? unavailable(b) : txt(b.text));

  // История событий с фильтрами сервера
  const hist = el("div", {}), ftype = el("select", { "aria-label": "Тип события" }, el("option", { value: "" }, "все типы"),
    ...Object.entries(EVENT_RU).map(([k, v]) => el("option", { value: k }, v)));
  const fagent = el("select", { "aria-label": "Сотрудник" }, el("option", { value: "" }, "все сотрудники"),
    ...(agents || []).map((a) => el("option", { value: a.agent_id }, a.display_name)));
  const loadHist = async () => {
    const q = new URLSearchParams({ limit: "1" });
    try {
      const head = await api("/api/events?" + q);
      const p = new URLSearchParams({ since: String(Math.max(0, (head.server_seq || 0) - 1000)), limit: "1000" });
      if (ftype.value) p.set("type", ftype.value);
      if (fagent.value) p.set("agent", fagent.value);
      const j = await api("/api/events?" + p);
      hist.replaceChildren(table([["№", (x) => x.server_seq, 1], ["время", (x) => ts(x.ts)], ["событие", (x) => EVENT_RU[x.type] || x.type],
        ["сотрудник", (x) => names[x.agent_id] || x.agent_id || "система"], ["задача", (x) => (x.payload || {}).name || "—"],
        ["детали", (x) => (x.error ? x.error.message || x.error.code : "")]], (j.events || []).slice(-100).reverse(), "событий нет"));
    } catch (e) { hist.replaceChildren(empty("История недоступна: " + e.message)); }
  };
  ftype.onchange = loadHist; fagent.onchange = loadHist;

  box.replaceChildren(
    kpis(kpi("Сотрудников в реестре", ov ? String(ov.staff.registered) : "—", ov ? Object.entries(ov.staff.by_status).map(([k, v]) => `${k} ${v}`).join(" · ") : ""),
      kpi("Отделов", agents ? String(Object.keys(deps).length) : "—"),
      kpi("Задачи сейчас", String(cur.length), ov ? Object.entries(ov.queue.counts || {}).map(([k, v]) => `${k} ${v}`).join(" · ") : ""),
      kpi("Передачи результатов", ov ? String((ov.handoffs.items || []).length) : "—", ov ? Object.entries(ov.handoffs.counts || {}).map(([k, v]) => `${k} ${v}`).join(" · ") : ""),
      kpi("Журнал событий", ov ? num(ov.journal.rows, 0) : "—", ov ? "последний № " + ov.journal.head_seq : ""),
      kpi("Ошибки (последние)", ov ? String((ov.errors || []).length) : "—", "", ov && (ov.errors || []).length ? "warn" : "ok")),
    el("div", { class: "g g21" },
      card("Сотрудники по отделам", agents ? el("div", {}, ...Object.entries(deps).map(([dep, list]) => el("div", { class: "mt" },
        el("div", { class: "h4" }, dep, el("span", { class: "chip" }, String(list.length))),
        table([["сотрудник", (a) => a.display_name], ["вид", (a) => a.agent_kind || "—"], ["состояние", (a) => chip(a.operational_state || a.operational_status)],
          ["текущая задача", (a) => a.current_task || "—"], ["последняя", (a) => a.last_task || "—"]], list, "нет", { short: true })))) : unavailable(d.agents)),
      card(["Живой поток", state], feed)),
    el("div", { class: "g g2" },
      card("Текущие задачи", table([["задача", (t) => t.name], ["сотрудник", (t) => names[t.agent_id] || t.agent_id], ["процесс", (t) => kindRu(t.kind)], ["статус", (t) => chip(t.status)],
        ["создана", (t) => ago(t.created_ms)]], cur, "сейчас задач нет — сотрудники ждут", { short: true })),
      card("Завершённые задачи", table([["задача", (t) => t.name], ["сотрудник", (t) => names[t.agent_id] || t.agent_id], ["статус", (t) => chip(t.status)],
        ["CPU, мс", (t) => t.cpu_ms ?? "—", 1], ["завершена", (t) => ts(t.finished_ms)]], done.slice(0, 30), "нет", { short: true }))),
    el("div", { class: "g g2" },
      card("Передачи результатов между сотрудниками", table([["от", (h) => names[h.source_agent] || h.source_agent], ["кому", (h) => names[h.target_agent] || h.target_agent],
        ["статус", (h) => chip(h.status)], ["отправлено", (h) => ts(h.last_sent_ms)], ["подтверждено", (h) => ts(h.acked_ms)]], ov ? (ov.handoffs.items || []).slice(0, 30) : null, "передач пока не было", { short: true })),
      card("Результаты отделов", table([["процесс", (w) => kindRu(w.kind)], ["завершён", (w) => ts(w.finished_ms)], ["проверка", (w) => w.verdict || "—"],
        ["", (w) => el("button", { class: "sm", onclick: () => openReport(w.workflow_id, reportSlot) }, "открыть")]], ov ? ov.reports : null, "результатов пока нет", { short: true }))),
    reportSlot,
    el("div", { class: "g g2" },
      textCard("Отчёт рыночного отдела", intel && intel.market_report, "обзоров рынка ещё не было"),
      textCard("Отчёт торговой команды", intel && intel.trading_report, "исследований торговой команды ещё не было")),
    el("div", { class: "g g2" },
      textCard("Сводка директора", glob && glob.director, "обзора директора ещё не было"),
      textCard("Макро-бриф", glob && glob.macro, "макро-брифа ещё не было")),
    card(["История событий", el("span", { class: "btnrow" }, ftype, fagent)], hist),
  );
  loadHist();
  return liveFeed(feed, state, { max: 40, names });
}
