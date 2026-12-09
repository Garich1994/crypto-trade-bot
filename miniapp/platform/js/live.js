// Живой поток событий корпорации (SSE /api/events/stream, журнал сервера). Только реальные события: нет событий —
// пустой список; обрыв — честное «нет связи»; нет пульса > 45 с — «данные устарели».
import { el, chip } from "./core.js";

export const EVENT_RU = {
  "task.queued": "задача в очереди", "task.started": "задача начата", "task.succeeded": "задача выполнена",
  "task.failed": "задача: сбой", "task.timed_out": "задача: таймаут", "task.retry_scheduled": "повтор задачи",
  "task.awaiting_approval": "ждёт решения владельца", "task.skipped": "задача пропущена", "task.cancelled": "задача отменена",
  "handoff.sent": "передача результата", "handoff.ack": "результат принят", "handoff.lost": "передача потеряна",
  "data.changed": "новые данные", "data.unavailable": "данные недоступны", "workflow.started": "процесс начат",
  "workflow.succeeded": "процесс завершён", "workflow.failed": "процесс: сбой", "workflow.cancelled": "процесс отменён",
  "agent.enabled": "сотрудник включён", "agent.disabled": "сотрудник выключен", "schedule.fired": "запуск по расписанию",
  "schedule.skipped": "расписание: пропуск", "decision.made": "решение", "system.recover": "восстановление после перезапуска",
};
const CLS = (t) => (/failed|timed_out|lost|unavailable/.test(t) ? "bad" : /succeeded|ack/.test(t) ? "ok"
  : /awaiting|retry|queued/.test(t) ? "wait" : "info");

/** Подключает поток к контейнеру; возвращает функцию отключения. names — {agent_id: display_name}. */
export function liveFeed(box, state, { max = 40, names = {} } = {}) {
  const items = [];
  let lastSeq = 0, lastBeat = Date.now(), es = null, closed = false;
  const list = el("div", { class: "feed", role: "log", "aria-live": "polite" });
  box.replaceChildren(list);
  const setState = (t, cls) => { if (state) { state.textContent = t; state.className = "chip " + (cls || ""); } };
  const paint = () => {
    if (!items.length) { list.replaceChildren(el("div", { class: "m-na" }, "событий пока нет — сотрудники ждут задач")); return; }
    list.replaceChildren(...items.map((e) => el("div", { class: "ev" },
      el("time", {}, String(e.ts || "").slice(11, 19) || "—"),
      el("div", {}, chip(CLS(e.type), EVENT_RU[e.type] || e.type), " ",
        el("span", {}, names[e.agent_id] || e.agent_id || "система"),
        el("small", {}, [(e.payload || {}).name, e.workflow_id].filter(Boolean).join(" · ") || " ")))));
  };
  const add = (e) => {
    if (!e || e.server_seq <= lastSeq) return;                       // дубль после переподключения
    lastSeq = e.server_seq; items.unshift(e); items.length = Math.min(items.length, max); paint();
  };
  const connect = (since) => {
    if (closed) return;
    es = new EventSource("/api/events/stream" + (since ? "?since=" + since : ""), { withCredentials: true });
    es.addEventListener("hello", (m) => {
      lastBeat = Date.now();
      try { if (JSON.parse(m.data).scope !== "owner") { es.close(); setState("сессия истекла", "bad"); } } catch { /* пропуск */ }
    });
    es.addEventListener("snapshot", (m) => { lastBeat = Date.now(); try { lastSeq = Math.max(lastSeq, JSON.parse(m.data).server_seq || 0); } catch { /* пропуск */ } });
    es.addEventListener("agent_event", (m) => { lastBeat = Date.now(); try { add(JSON.parse(m.data)); } catch { /* пропуск */ } });
    es.addEventListener("heartbeat", () => { lastBeat = Date.now(); setState("поток подключён", "ok"); });
    es.addEventListener("resync", () => { es.close(); items.length = 0; lastSeq = 0; paint(); setTimeout(() => connect(), 1000); });
    es.addEventListener("reconnect", () => { es.close(); setTimeout(() => connect(lastSeq), 500); });
    es.onopen = () => setState("поток подключён", "ok");
    es.onerror = () => setState("нет связи, переподключение…", "wait");
  };
  // История последних событий (REST), затем живой поток с того же номера
  const get = (q) => fetch("/api/events?" + q, { credentials: "same-origin", cache: "no-store" }).then((r) => r.json());
  get("limit=1").then((h) => get(`since=${Math.max(0, ((h && h.server_seq) || 0) - 150)}&limit=150`)).then((j) => {
    if (closed) return;
    ((j && j.events) || []).slice(-max).forEach(add);
    paint(); connect(lastSeq);
  }).catch(() => { paint(); connect(); });
  const iv = setInterval(() => { if (Date.now() - lastBeat > 45000) setState("данные устарели (нет пульса > 45 с)", "wait"); }, 5000);
  paint(); setState("подключение…", "");
  return () => { closed = true; clearInterval(iv); if (es) es.close(); };
}
