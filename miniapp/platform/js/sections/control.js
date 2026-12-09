// Control Center — здоровье сервера и ресурсы, планировщик, одобрения, запуск заданий, включение модулей
// сотрудников, источники данных и права, аудит действий, совместимые режимы. Команды — только официальные endpoints;
// успех показывается только по ответу сервера.
import { el, card, chip, num, ts, ago, ageSec, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, row, rows, post, toast, launch, refresh, busy } from "../core.js";
import { kindRu } from "./command.js";
import * as PK from "../passkey.js";

const mask = (id) => (id == null ? "—" : String(id).length > 4 ? "…" + String(id).slice(-3) : "…");
const act = (fn) => (ev) => busy(ev.currentTarget, fn);

async function cmd(path, okText) {
  try { await post(path, {}); toast(okText, "ok"); refresh(); } catch (e) { toast("Не выполнено: " + e.message, "bad"); refresh(); }
}
async function toggle(a) {
  try { await post(`/api/corp/agents/${encodeURIComponent(a.agent_id)}/enabled`, { enabled: !a.enabled }); toast((a.enabled ? "Выключен: " : "Включён: ") + a.display_name, "ok"); refresh(); }
  catch (e) { toast("Не выполнено: " + e.message, "bad"); refresh(); }
}

function codesBox(codes) {
  const text = codes.join("\n");
  const copy = el("button", { class: "sm" }, "Скопировать");
  copy.onclick = async () => { try { await navigator.clipboard.writeText(text); toast("Скопировано", "ok"); } catch { toast("Скопируйте вручную", "warn"); } };
  return el("div", { class: "codes-box" }, note("Новые коды восстановления — сохраните их вне этого устройства. Прежние неиспользованные коды больше не действуют. Повторно коды не показываются.", "warn"),
    el("pre", { class: "codes" }, text), copy);
}

function accessCard(pk) {
  const out = el("div", {});
  if (isBad(pk)) return card("Доступ владельца: passkeys", unavailable(pk));
  const keys = (pk.passkeys || []).filter((k) => !k.revoked);
  const add = el("button", { class: "primary sm" }, "Добавить passkey на этом устройстве");
  add.onclick = act(async () => {
    try {
      const d = await PK.register(PK.deviceLabel());
      toast("Passkey добавлен", "ok");
      if (d.recovery_codes) out.replaceChildren(codesBox(d.recovery_codes)); else refresh();
    } catch (e) { toast("Не добавлен: " + e.message, "bad"); }
  });
  const reissue = el("button", { class: "sm" }, "Выпустить новые коды восстановления");
  reissue.onclick = act(async () => {
    if (!confirm("Выпустить новые коды? Прежние неиспользованные коды перестанут действовать.")) return;
    try { out.replaceChildren(codesBox((await post("/api/owner/recovery-codes", {})).recovery_codes)); }
    catch (e) { toast("Не выполнено: " + e.message, "bad"); }
  });
  const revoke = (k) => el("button", { class: "ghost sm", onclick: act(async () => {
    if (!confirm(`Отозвать passkey «${k.label}»? Войти с этого устройства по нему будет нельзя.`)) return;
    try { await post("/api/owner/passkeys/revoke", { credential_ref: k.credential_ref }); toast("Passkey отозван", "ok"); } catch (e) { toast("Не выполнено: " + e.message, "bad"); }
    refresh();
  }) }, "Отозвать");
  if (!pk.enabled) {
    return card("Доступ владельца: passkeys", note("Вход по passkey на сервере не включён (WEBAUTHN_RP_ID не задан). Пока работает вход через Telegram.", "warn"));
  }
  return card(["Доступ владельца: passkeys", chip(keys.length ? "ok" : "wait", keys.length ? `${keys.length} действует` : "не добавлен")],
    keys.length ? table([["устройство", (k) => k.label], ["добавлен", (k) => ts(k.created_at * 1000)], ["последний вход", (k) => (k.last_used ? ts(k.last_used * 1000) : "—")], ["", (k) => revoke(k)]], keys, "нет", { short: true })
      : note("Passkey ещё не добавлен: вход сейчас только через Telegram. Добавьте passkey — тогда платформа доступна и без Telegram.", "warn"),
    rows(row("Коды восстановления (осталось)", pk.recovery_left != null ? String(pk.recovery_left) : "—")),
    PK.supported() ? el("div", { class: "btnrow" }, add, keys.length ? reissue : null) : note("Этот браузер не поддерживает passkeys.", "warn"),
    note("Потеряли устройство: войдите по коду восстановления или через Telegram и отзовите его здесь. Нет ни того, ни другого — ссылка с сервера: docker compose exec bot python scripts/owner_access.py enroll-link", "mt"),
    out);
}

export async function render(box, { force }) {
  const d = await loadAll({ health: "/api/admin/health", metrics: "/api/admin/metrics?days=1", ov: "/api/corp/overview", appr: "/api/corp/approvals",
    agents: "/api/agents", audit: "/api/admin/audit?limit=60", intel: "/api/owner/intel?tf=1h", fin: "/api/3d/finance", pk: "/api/owner/passkeys" }, force);
  // кнопки запуска — ровно те задания, которые сервер принимает (RESEARCH_KINDS), а не список в коде страницы
  const jobs = !isBad(d.fin) && Array.isArray(d.fin.owner_commands) ? d.fin.owner_commands : null;
  const h = isBad(d.health) ? null : d.health.health, ov = isBad(d.ov) ? null : d.ov;
  const met = isBad(d.metrics) ? null : d.metrics;
  const ms = met ? met.metrics || {} : {};
  const res = ov ? ov.resources : null, stor = ov ? ov.storage : null;
  const ap = isBad(d.appr) ? null : d.appr.approvals || [];
  const agents = isBad(d.agents) ? null : d.agents.agents || [];
  const intel = isBad(d.intel) ? null : d.intel;
  const running = ov ? (ov.workflows || []).filter((w) => w.status === "running") : [];
  const beats = h ? Object.entries(h.heartbeats_age_sec || {}).sort((a, b) => b[1] - a[1]) : [];

  box.replaceChildren(
    kpis(kpi("Версия сервера", h ? h.version : "—", "production · paper-режим"),
      kpi("Память процесса", res && res.measured ? res.rss_mb + " МБ" : "не измерено", res && res.measured ? "load 1 мин " + res.loadavg_1m : ""),
      kpi("Хранилище корпорации", stor && stor.measured ? stor.total_mb + " МБ" : "—", "SQLite"),
      kpi("Покрытие мониторинга (сутки)", ms.coverage_pct != null ? num(ms.coverage_pct, 1) + "%" : "—", ms.samples != null ? `${ms.samples} снимков` : ""),
      kpi("Резервные копии", h && h.backups ? String(h.backups.count ?? "—") : "—", h && h.backups && h.backups.latest_age_hours != null ? "последняя " + num(h.backups.latest_age_hours, 1) + " ч назад" : "",
        h && h.backups && h.backups.last_verify_ok === false ? "bad" : ""),
      kpi("Планировщик", ov ? (ov.scheduler.enabled ? "включён" : "выключен") : "—", ov ? `${(ov.scheduler.jobs || []).length} заданий` : "", ov && ov.scheduler.enabled ? "ok" : "warn")),
    el("div", { class: "g g2" },
      card(["Одобрения владельца", el("span", { class: "chip " + (ap && ap.length ? "wait" : "ok") }, ap ? String(ap.length) : "—")],
        ap ? table([["задача", (a) => a.name || a.task_id], ["процесс", (a) => kindRu(a.kind || "")], ["с", (a) => ago(a.created_ms || a.updated_ms)],
          ["решение", (a) => el("span", { class: "btnrow" }, el("button", { class: "sm primary", onclick: act(() => cmd(`/api/corp/approvals/${encodeURIComponent(a.task_id)}/approve`, "Одобрено")) }, "Одобрить"),
            el("button", { class: "sm", onclick: act(() => cmd(`/api/corp/approvals/${encodeURIComponent(a.task_id)}/reject`, "Отклонено")) }, "Отклонить"))]], ap, "ни одна задача не ждёт решения") : unavailable(d.appr),
        note(d.appr && d.appr.note ? d.appr.note : "Подтверждение относится только к воротам задачи и не разрешает торговлю.", "mt")),
      card("Запуск заданий корпорации", jobs ? el("div", { class: "btnrow" }, ...jobs.map((j) => el("button", { onclick: (ev) => launch(j.kind, kindRu(j.kind), ev.currentTarget) }, kindRu(j.kind))))
          : unavailable(d.fin, "список заданий"),
        note("Задания идемпотентны и ограничены суточными лимитами; планировщик выполняет их сам по расписанию.", "mt"),
        running.length ? el("div", { class: "mt" }, el("div", { class: "h4" }, "Выполняются сейчас"), ...running.map((w) => row(kindRu(w.kind),
          el("button", { class: "sm danger", onclick: act(() => cmd(`/api/corp/workflows/${w.workflow_id}/cancel`, "Отменено")) }, "Отменить")))) : null)),
    card("Планировщик", ov ? table([["задание", (j) => kindRu(j.name)], ["интервал, ч", (j) => num(j.interval_s / 3600, 1), 1], ["следующий запуск", (j) => ts(j.next_run_ms)],
      ["последний", (j) => ts(j.last_run_ms)], ["итог", (j) => (j.last_status ? chip(j.last_status) : "—")], ["сегодня / лимит", (j) => `${j.runs_today}/${j.max_runs_per_day}`, 1]],
      ov.scheduler.jobs, "задания не определены") : unavailable(d.ov), ov ? note(ov.scheduler.note || "") : null),
    el("div", { class: "g g2" },
      card("Фоновые задачи сервера (пульс)", h ? table([["задача", (b) => b[0]], ["возраст пульса", (b) => ageSec(b[1]), 1], ["", (b) => chip(b[1] > 900 ? "stale" : "ok")]], beats, "нет данных", { short: true }) : unavailable(d.health),
        h && h.alerts_delivery ? note("Доставка алертов: " + Object.entries(h.alerts_delivery).map(([k, v]) => `${k} ${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · "), "mt") : null),
      card("Запросы к источникам сегодня", ov ? rows(...Object.entries(ov.http_requests_today || {}).map(([k, v]) => row(k, `${v} / ${ov.http_limits[k] || "?"}`))) : unavailable(d.ov))),
    card("Сотрудники: включение модулей", agents ? table([["сотрудник", (a) => a.display_name], ["отдел", (a) => a.department_name], ["состояние", (a) => chip(a.operational_state || a.operational_status)],
      ["модуль", (a) => (a.operational_status === "active" ? el("button", { class: "sm", disabled: a.critical && a.enabled, title: a.critical ? "критическую службу нельзя выключить" : null,
        onclick: () => toggle(a) }, a.critical && a.enabled ? "критическая" : a.enabled ? "выключить" : "включить") : chip(a.operational_status === "planned" ? "planned" : "unavailable", a.operational_status === "planned" ? "вакансия" : "недоступен"))]],
      agents, "реестр пуст") : unavailable(d.agents)),
    el("div", { class: "g g2" },
      card("Источники данных", ov ? table([["источник", (s) => s.name], ["статус", (s) => chip(s.status)], ["лимит в сутки", (s) => (s.limits && s.limits.requests_per_day) || "—", 1], ["примечание", (s) => s.note || ""]],
        ov.sources, "нет", { short: true }) : unavailable(d.ov),
        intel ? table([["личный источник", (r) => r.source], ["статус", (r) => chip(r.status)], ["разрешено сейчас", (r) => Object.entries(r.effective || {}).filter(([, v]) => v).map(([k]) => k).join(", ") || "ничего"]],
          intel.sources, "нет", { short: true }) : null),
      card("Права использования данных", intel ? table([["режим", (r) => r.title || r.mode], ["состояние", (r) => chip(r.status === "ON" ? "on" : "off")], ["основание", (r) => r.basis],
        ["что нужно для включения", (r) => r.needed || "—"]], intel.rights || [], "нет", { short: true }) : unavailable(d.intel))),
    el("div", { class: "g g2" },
      card("Аудит действий (последние)", isBad(d.audit) ? unavailable(d.audit) : table([["время", (e) => ts(e.ts)], ["действие", (e) => e.action || e.event], ["кто", (e) => mask(e.actor_id)],
        ["канал", (e) => e.channel || ""], ["цель", (e) => e.target || ""], ["итог", (e) => e.result || ""]], d.audit.events || [], "записей нет", { short: true }),
        note("Идентификаторы пользователей скрыты; IP-адреса не показываются.", "mt")),
      card("Недоступные функции и почему", ov ? table([["функция", (x) => x.feature], ["почему", (x) => x.why]], ov.unavailable_features, "нет", { short: true }) : unavailable(d.ov))),
    accessCard(d.pk),
    card("Совместимые режимы и классические панели", rows(
      row(el("span", {}, el("b", {}, "Telegram Mini App"), el("div", { class: "note" }, "старый интерфейс бота: сканер, бумажный счёт, журнал, алерты")), el("a", { class: "btn sm", href: "/tg" }, "Открыть /tg")),
      row(el("span", {}, el("b", {}, "Классический Command Center"), el("div", { class: "note" }, "прежняя панель владельца (без изменений)")), el("a", { class: "btn sm", href: "/owner/command" }, "Открыть")),
      row(el("span", {}, el("b", {}, "Глобальный центр (19 вкладок)")), el("a", { class: "btn sm", href: "/owner/global" }, "Открыть")),
      row(el("span", {}, el("b", {}, "Крипто-центр")), el("a", { class: "btn sm", href: "/owner/intel" }, "Открыть")),
      row(el("span", {}, el("b", {}, "Strategy Laboratory")), el("a", { class: "btn sm", href: "/lab" }, "Открыть")))),
  );
}
