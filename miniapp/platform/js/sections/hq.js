// 3D Headquarters — вход в клиент команды CryptoPilot 3D (/3d/, та же сессия). Платформа не дублирует 3D-клиент:
// здесь — состояние установленной сборки, этажи и отделы с их сотрудниками из реестра сервера.
import { el, card, row, rows, chip, table, HQ_URL, unavailable, isBad, loadAll, kpi, kpis, num, empty } from "../core.js";
import { portal } from "./command.js";

const FLOORS = [
  [5, "executive", "Executive Command Center", "кабинет владельца, Finance Command Center"],
  [4, "risk", "Risk & Portfolio Management", "риск, финансы, операции"],
  [3, "quant", "Quant Research", "исследования рынка, Strategy Lab"],
  [2, "intelligence", "Market Intelligence", "аналитика, регуляторы"],
  [1, "trading", "Trading Floor", "центр данных, торговый этаж"],
];

async function build() {
  try {
    const r = await fetch("/3d/build.json", { credentials: "same-origin", cache: "no-store" });
    if (!r.ok) return { status: r.status === 404 ? "not_installed" : "unavailable", reason: "3D-сборка на этом сервере не установлена (HTTP " + r.status + ")" };
    return { status: "ok", ...(await r.json()) };
  } catch { return { status: "unavailable", reason: "нет связи" }; }
}

export async function render(box, { force }) {
  const [b, d] = await Promise.all([build(), loadAll({ agents: "/api/agents", fin: "/api/3d/finance" }, force)]);
  const agents = isBad(d.agents) ? null : d.agents.agents || [];
  const deps = {};
  for (const a of agents || []) (deps[a.department_name] = deps[a.department_name] || []).push(a);
  const working = (agents || []).filter((a) => a.operational_state === "running" || a.current_task).length;

  box.replaceChildren(
    kpis(
      kpi("3D-сборка", b.status === "ok" ? String(b.build_id || "").slice(0, 12) : "не установлена", b.status === "ok" ? `${num(b.files, 0)} файлов · контракт ${String((b.contract && b.contract.commit) || "").slice(0, 8) || "—"}` : b.reason, b.status === "ok" ? "" : "warn"),
      kpi("Отделы", agents ? String(Object.keys(deps).length) : "—", "из реестра сотрудников сервера"),
      kpi("Сотрудники", agents ? String(agents.length) : "—", "алгоритмы и службы; LLM-агентов нет"),
      kpi("Сейчас работают", agents ? String(working) : "—", "по реальным задачам; остальные ждут")),
    el("div", { class: "g g2" }, portal("hq"), portal("terminal")),
    el("div", { class: "g g12" },
      card("Этажи штаб-квартиры", el("div", { class: "floors" }, ...FLOORS.map(([lvl, id, t, s]) => el("div", { class: "floor" },
        el("span", { class: "lvl" }, String(lvl)), el("div", {}, el("b", {}, t), el("small", {}, s)),
        b.status === "ok" ? el("a", { class: "btn sm", href: HQ_URL("lite") + "&floor=" + id }, "Открыть") : chip("not_installed")))),
        el("div", { class: "note mt" }, "Визуализация — работа команды CryptoPilot 3D (Phase 12). Сотрудники в 3D двигаются и передают результаты только по событиям сервера; нет событий — сотрудник ждёт. Цены и котировки в 3D не передаются.")),
      card("Режимы графики", rows(
        row(el("span", {}, el("b", {}, "Professional Terminal"), el("div", { class: "note" }, "без 3D, для телефона и слабых ПК")), el("a", { class: "btn sm", href: HQ_URL("terminal") }, "Открыть")),
        row(el("span", {}, el("b", {}, "Lite Office"), el("div", { class: "note" }, "лёгкая 3D-графика, 30 FPS")), el("a", { class: "btn sm", href: HQ_URL("lite") }, "Открыть")),
        row(el("span", {}, el("b", {}, "Realistic Headquarters"), el("div", { class: "note" }, "высокое качество, нужна видеокарта")), el("a", { class: "btn sm", href: HQ_URL("high") }, "Открыть")),
        row(el("span", {}, el("b", {}, "Cinematic Ultra"), el("div", { class: "note" }, "только по желанию; самый тяжёлый")), el("a", { class: "btn sm", href: HQ_URL("ultra") }, "Открыть"))),
        el("div", { class: "note mt" }, "Возврат из 3D — кнопка «← Платформа» в шапке 3D-клиента; повторный вход не нужен."))),
    card("Отделы и сотрудники (реестр сервера)", agents ? (Object.keys(deps).length ? el("div", {}, ...Object.entries(deps).map(([dep, list]) => el("div", { class: "mt" },
      el("div", { class: "h4" }, dep, el("span", { class: "chip" }, String(list.length))),
      table([["сотрудник", (a) => a.display_name], ["вид", (a) => a.agent_kind || "—"], ["состояние", (a) => chip(a.operational_state || a.operational_status)],
        ["текущая задача", (a) => a.current_task || "—"]], list, "нет", { short: true })))) : empty("реестр пуст")) : unavailable(d.agents, "сотрудники")),
  );
}
