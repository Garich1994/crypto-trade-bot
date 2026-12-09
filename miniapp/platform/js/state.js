// Единая модель состояний контуров исполнения. Владелец различает шесть понятий — они не смешиваются в одну метку:
//   подключён · работает · исполнение разрешено · данные устарели · недоступен · остановлен.
// Каждый контур показывается тремя независимыми метками: подключение, работа, исполнение. Нет сведений — «нет данных»,
// а не «работает» и не ноль. Платформа ничего не включает: только отображает поля сервера и сводки с ПК владельца.
import { el, chip, ageSec } from "./core.js";

/** Сводка MT5 с ПК считается устаревшей, если старше часа (выгрузка — каждые 15 минут). */
export const MT5_STALE_S = 3600;

export const STATES = [
  ["connected", "ok", "подключён", "сервер или ПК владельца видят площадку и получают от неё сведения"],
  ["working", "ok", "работает", "контур выполняет свой цикл: учёт, решения, сверка (без этого — «не запущен»)"],
  ["exec_on", "run", "исполнение разрешено", "владелец явно разрешил исполнение в этом контуре (для внешних — демо-заявки)"],
  ["stale", "wait", "данные устарели", "последние сведения старше допустимого — текущее состояние неизвестно"],
  ["unavailable", "bad", "недоступен", "источник сведений отвечает ошибкой или не читается"],
  ["stopped", "bad", "остановлен", "сработала аварийная остановка или отдел остановлен защитной проверкой"],
];
const S = Object.fromEntries(STATES.map(([k, cls, ru]) => [k, [cls, ru]]));
const mk = (k, label) => el("span", { class: "chip " + S[k][0], title: k }, label || S[k][1]);
const vac = (label, title) => el("span", { class: "chip vac", title: title || label }, label);

/** Три метки контура: {conn, work, exec} — элементы chip. ctx: { va, mt5 } из /api/3d/finance. */
export function contourState(c, ctx = {}) {
  if (c.kind === "internal") {
    const va = ctx.va, book = c.contour === "experimental" ? "experimental" : "main";
    const ok = va && !va.status && va[book];
    return {
      conn: vac("внутренний", "виртуальный учёт на сервере; внешней площадки нет"),
      work: va == null ? vac("нет данных") : ok ? mk("working") : mk("unavailable"),
      exec: vac(c.contour === "experimental" ? "виртуальное · гипотезы" : "виртуальное · только допущенные",
        "сделки только в виртуальном учёте; реальных и демо-заявок нет"),
    };
  }
  if (c.contour === "mt5_demo") {
    const m = ctx.mt5;
    if (!m || m.status !== "ok") return { conn: vac("не подключён"), work: vac("нет данных"), exec: vac("исполнение не разрешено") };
    const stale = m.age_s != null && m.age_s > MT5_STALE_S;
    const d = m.desk || {};
    const age = m.age_s != null ? " · сводка " + ageSec(m.age_s) + " назад" : "";
    const live = ["connected", "connected_demo"].includes(m.connection);
    const conn = stale ? mk("stale", "данные устарели" + age)
      : live ? mk("connected", "подключён" + age)
        : m.connection && m.connection !== "unknown" ? chip(m.connection) : vac("нет сведений о подключении");
    let work;
    if (d.kill_switch_engaged || d.stopped) work = mk("stopped");
    else if (stale) work = mk("stale");
    // «работает» — только если цикл на ПК сейчас жив (сводку выгрузил работающий цикл или его статус свежий);
    // последний записанный режим сам по себе не значит, что отдел работает
    else if (live && d.mode && d.mode !== "not_running") work = mk("working");
    else work = vac("цикл не запущен", d.mode ? `торговый цикл на ПК сейчас не работает; последний шаг — режим ${d.mode}` : "торговый цикл на ПК не запускался");
    // владелец включает эксперимент командой activate-experimental — значение настройки «experimental_on»
    const exec = ["on", "experimental_on"].includes(d.execution_setting) ? mk("exec_on") : vac("исполнение не разрешено");
    return { conn, work, exec };
  }
  // прочие внешние (Alpaca Paper): журнал контура на сервере
  const conn = c.status === "ledger" ? mk("connected") : c.status === "unavailable" ? mk("unavailable") : vac("не подключён");
  const work = c.status === "ledger" ? (c.snapshot_ms ? mk("working") : vac("снимков счёта нет")) : vac("нет данных");
  const exec = c.execution_enabled ? mk("exec_on") : vac("исполнение не разрешено");
  return { conn, work, exec };
}

export function stateLegend() {
  return el("div", { class: "rows" }, ...STATES.map(([k, , ru, d]) =>
    el("div", { class: "row" }, el("span", {}, mk(k, ru)), el("span", { class: "note" }, d))));
}
