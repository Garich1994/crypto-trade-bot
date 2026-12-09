// Executive Command Center — первая страница владельца после входа. Всё — из ответов сервера:
// /api/3d/finance (учёт виртуальных контуров, исследования, сотрудники), /api/corp/overview, /api/admin/health,
// /api/corp/approvals, /api/owner/global (сводка директора). Нет поля — «нет данных», а не ноль.
import { el, card, kpi, kpis, row, rows, chip, usd, num, ts, ago, ageSec, table, unavailable, isBad, txt, loadAll, icon,
  HQ_URL, empty, post, toast, invalidate } from "../core.js";
import { liveFeed } from "../live.js";
import { contourState } from "../state.js";

export const CONTOUR_RU = { internal_paper: "Внутренний paper", experimental: "Experimental", mt5_demo: "MT5 Demo", alpaca_paper: "Alpaca Paper" };
const KIND_RU = { macro_brief: "макро-бриф", calendar: "календарь", global_markets: "глобальные рынки", market_review: "обзор рынка",
  trading_research: "исследование торговой команды", news_scan: "новости", director_review: "обзор директора",
  onchain_review: "on-chain обзор", arbitrage_watch: "наблюдение арбитража" };
export const kindRu = (k) => KIND_RU[k] || k;

export function contourRows(contours, fin) {
  if (!Array.isArray(contours)) return unavailable(contours, "контуры");
  const ctx = { va: fin ? fin.virtual_accounts : null, mt5: fin ? fin.mt5_research : null };
  return rows(...contours.map((c) => {
    const s = contourState(c, ctx);
    return row(el("span", {}, el("b", {}, CONTOUR_RU[c.contour] || c.title || c.contour),
      el("div", { class: "note" }, c.kind === "internal" ? "внутренний учёт (виртуальные счета)" : "внешний демо · реальных денег нет")),
    el("span", { class: "chips" }, s.conn, s.work, s.exec));
  }));
}

export function portal(kind) {
  const hq = kind === "hq";
  return el("section", { class: "card portal" },
    el("div", { class: "bg", html: icon(hq ? "building" : "pulse") }),
    el("div", { class: "ph" }, el("span", { class: "pi", html: icon(hq ? "cube" : "chart", "lg") }),
      el("div", {}, el("h2", {}, hq ? "3D Headquarters" : "Professional Terminal"),
        el("div", { class: "note" }, hq ? "клиент команды CryptoPilot 3D · та же сессия" : "терминал 3D-команды без 3D-графики · та же сессия"))),
    el("p", {}, hq ? "Пять этажей штаб-квартиры: Trading Floor, Market Intelligence, Quant Research, Risk & Portfolio и кабинет владельца. Сотрудники работают только по реальным событиям сервера; нет событий — ожидание."
      : "Лента корпорации, сотрудники, задачи, передачи и Finance Command Center в профессиональном виде. Лёгкий режим: без загрузки 3D, подходит для телефона."),
    el("div", { class: "btnrow" },
      hq ? el("a", { class: "btn primary", href: HQ_URL("lite") }, "Открыть 3D · Lite") : el("a", { class: "btn primary", href: HQ_URL("terminal") }, "Открыть Professional Terminal"),
      hq ? el("a", { class: "btn", href: HQ_URL("high") }, "Realistic") : el("a", { class: "btn", href: "#/terminal" }, "Графики платформы")));
}

function accountKpis(fin) {
  const va = fin && fin.virtual_accounts;
  if (!va || va.status) return [kpi("Виртуальные счета", "нет данных", (va && va.reason) || "учёт недоступен", "warn")];
  const m = va.main || {}, x = va.experimental || {};
  return [
    kpi("Капитал · основной виртуальный счёт", usd(m.capital_usd, 0), "свободно " + usd(m.cash_usd, 0)),
    kpi("Реализованный результат · основной", usd(m.realized_pnl_usd), "сегодня " + usd(m.today_realized_usd) +
      (m.realized_roi_pct != null ? " · " + num(m.realized_roi_pct, 2) + "% за всё время" : "")),
    kpi("Капитал · экспериментальный счёт", usd(x.capital_usd, 0), "результат " + usd(x.realized_pnl_usd)),
  ];
}

export async function render(box, { force }) {
  const d = await loadAll({ fin: "/api/3d/finance", ov: "/api/corp/overview", health: "/api/admin/health",
    appr: "/api/corp/approvals", glob: "/api/owner/global", agents: "/api/agents", inbox: "/api/owner/inbox?limit=15" }, force);
  const fin = isBad(d.fin) ? null : d.fin, ov = isBad(d.ov) ? null : d.ov, h = isBad(d.health) ? null : d.health.health;
  const lab = fin && fin.lab, mt5 = fin && fin.mt5_research, staff = ov && ov.staff;
  const active = staff ? (staff.by_status.active || 0) : null;   // by_status содержит только ненулевые группы
  const errs = ov ? ov.errors || [] : null;

  const top = kpis(
    ...accountKpis(fin),
    kpi("Strategy Lab · подтверждено вне выборки", lab ? `${lab.confirmed_oos ?? "—"} из ${lab.tested_oos ?? "—"}` : "нет данных",
      lab ? "отклонено " + (lab.rejected_share != null ? num(lab.rejected_share * 100, 0) + "%" : "—") : ""),
    kpi("Исследования MT5", mt5 && mt5.status === "ok" ? num(mt5.studies, 0) : "нет сводки",
      mt5 && mt5.status === "ok" ? `подтверждено ${mt5.confirmed ?? "—"} · наблюдение ${mt5.forward_observing ?? "—"}` : "сводка с ПК не выгружена",
      mt5 && mt5.status === "ok" ? "" : "warn"),
    kpi("Сотрудники в работе", active != null ? `${active} / ${staff.registered}` : "—", "алгоритмы и службы; LLM-агентов " + (fin ? fin.staff.llm_agents : "—")),
    kpi("Ошибки задач (последние)", errs ? String(errs.length) : "—", errs && errs.length ? "последняя " + ago(errs[0].finished_ms) : "нет ошибок",
      errs && errs.length ? "warn" : "ok"),
    kpi("Расходы проекта", fin && fin.costs ? usd(fin.costs.usd) : "нет данных", fin && fin.costs ? "платных API и моделей нет" : "сервер не ответил"));

  // Состояние сервера
  let health;
  if (!h) health = unavailable(d.health, "здоровье сервера");
  else {
    const beats = Object.entries(h.heartbeats_age_sec || {});
    const worst = beats.reduce((a, b) => (b[1] > a[1] ? b : a), ["—", 0]);
    const b = h.backups || {};
    health = rows(
      row("Версия сервера", el("b", { class: "mono" }, h.version || "—")),
      row("Фоновые задачи (пульс)", beats.length ? el("span", {}, chip(worst[1] > 900 ? "stale" : "ok", worst[1] > 900 ? "есть отставание" : "в порядке"),
        " ", el("span", { class: "note" }, `${beats.length} задач · худший ${worst[0]} ${ageSec(worst[1])}`)) : "нет данных"),
      row("Резервные копии", b.count != null ? el("span", {}, !b.count ? chip("no_data", "копий нет") : chip(b.last_verify_ok === false ? "failed" : "ok", b.last_verify_ok === false ? "проверка не прошла" : "в порядке"),
        " ", el("span", { class: "note" }, `${b.count} шт · последняя ${b.latest_age_hours != null ? num(b.latest_age_hours, 1) + " ч назад" : "—"}`)) : "нет данных"),
      row("Планировщик", ov ? el("span", {}, chip(ov.scheduler.enabled ? "ok" : "off", ov.scheduler.enabled ? "включён" : "выключен"), " ",
        el("span", { class: "note" }, `${(ov.scheduler.jobs || []).length} заданий`)) : "—"),
      row("Торговое разрешение агентов", fin ? chip("none", fin.trading_permission === "none" ? "нет" : fin.trading_permission) : "нет данных"));
  }

  // Требует внимания владельца
  const att = [];
  const ap = isBad(d.appr) ? null : d.appr.approvals || [];
  if (ap && ap.length) att.push(...ap.slice(0, 5).map((a) => row(el("span", {}, chip("awaiting_approval"), " ", a.name || a.task_id),
    el("span", { class: "btnrow" },
      el("button", { class: "sm primary", onclick: () => decide(a.task_id, "approve") }, "Одобрить"),
      el("button", { class: "sm", onclick: () => decide(a.task_id, "reject") }, "Отклонить")))));
  if (errs && errs.length) att.push(...errs.slice(0, 3).map((t) => row(el("span", {}, chip(t.status), " ", t.name, el("div", { class: "note" }, (t.error && (t.error.message || t.error.code)) || "")),
    el("span", { class: "note" }, ago(t.finished_ms)))));
  if (mt5 && mt5.status !== "ok") att.push(row(el("span", {}, chip("not_connected"), " Сводка MT5 с ПК владельца не выгружена"), el("a", { href: "#/desk" }, "Trading Desk →")));
  if (h && h.backups && h.backups.last_error) att.push(row(el("span", {}, chip("error"), " Резервное копирование: " + h.backups.last_error), ""));

  // Последние процессы корпорации
  const wfs = fin ? fin.workflows : null;
  const feedBox = el("div", {}), feedState = el("span", { class: "chip" }, "…");
  const names = Object.fromEntries(((d.agents && d.agents.agents) || []).map((a) => [a.agent_id, a.display_name]));
  const dir = d.glob && !isBad(d.glob) ? d.glob.director : null;

  box.replaceChildren(
    top,
    el("div", { class: "g g2" }, portal("hq"), portal("terminal")),
    el("div", { class: "g g3" },
      card(["Контуры исполнения", el("a", { href: "#/desk", class: "note" }, "Trading Desk →")], fin ? contourRows(fin.contours, fin) : unavailable(d.fin),
        el("div", { class: "note mt" }, "Внешние демо-ордера отправляет только торговый отдел после решения владельца (activate-experimental).")),
      card("Состояние сервера", health),
      card(["Требует внимания", el("span", { class: "chip " + (att.length ? "wait" : "ok") }, att.length ? String(att.length) : "всё спокойно")],
        att.length ? rows(...att) : empty("Одобрений не ждёт ни одна задача, ошибок нет."))),
    el("div", { class: "g g12" },
      card(["Сводка директора", dir && dir.finished_ms ? el("span", { class: "note" }, ts(dir.finished_ms)) : null],
        dir && !isBad(dir) ? txt(dir.text) : unavailable(dir, "сводка директора") || empty("обзора директора ещё не было"),
        el("div", { class: "btnrow mt" }, el("a", { class: "btn sm", href: "#/corp" }, "Corporate Intelligence"), el("a", { class: "btn sm", href: "#/markets" }, "Global Markets"))),
      card(["Живой поток корпорации", feedState], feedBox)),
    inboxCard(d.inbox),
    card(["Последние процессы", el("a", { href: "#/control", class: "note" }, "Control Center →")],
      Array.isArray(wfs) ? table([["процесс", (w) => kindRu(w.kind)], ["статус", (w) => chip(w.status)], ["завершён", (w) => ts(w.finished_ms)]], wfs.slice(0, 10), "процессов ещё не было", { short: true })
        : unavailable(d.fin)),
  );
  return liveFeed(feedBox, feedState, { max: 30, names });
}

// Уведомления владельца (Сторож, исполнение виртуальных позиций, дайджест): без Telegram — единственный канал,
// с Telegram — копия отправленного. Текст — как есть, без разметки.
function inboxCard(ib) {
  if (isBad(ib)) return card("Уведомления", unavailable(ib, "уведомления"));
  const items = ib.items || [];
  return card(["Уведомления", el("span", { class: "note" }, ib.channel === "inbox" ? "только на платформе" : "копия сообщений Telegram")],
    items.length ? rows(...items.map((m) => row(el("span", { class: "pre-wrap" }, m.text), el("span", { class: "note" }, ts(m.ts * 1000)))))
      : empty("Уведомлений пока нет."));
}

async function decide(tid, what) {
  try {
    const id = encodeURIComponent(tid);
    await post(what === "approve" ? `/api/corp/approvals/${id}/approve` : `/api/corp/approvals/${id}/reject`, {});
    toast(what === "approve" ? "Одобрено — задача продолжит работу" : "Отклонено", "ok");
    invalidate("/api/corp"); location.hash = location.hash;          // перерисовка раздела
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  } catch (e) { toast("Не выполнено: " + e.message, "bad"); }
}
