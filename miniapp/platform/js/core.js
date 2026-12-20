// Общие помощники платформы: запросы к API (та же серверная сессия, что у Telegram-режима и 3D), DOM, форматы,
// честные состояния «нет данных». Платформа ничего не выдумывает и не досчитывает: показывает поля сервера как есть.
import { icon } from "../ds/icons.js";

export { icon };
export const $ = (s, root = document) => root.querySelector(s);

export function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "html") e.innerHTML = v;                       // только для своих SVG-иконок
    else if (k.startsWith("on") && typeof v === "function") e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids.flat()) {
    if (k === null || k === undefined || k === false) continue;
    e.append(k instanceof Node ? k : document.createTextNode(String(k)));
  }
  return e;
}
export const ic = (name, cls = "") => el("span", { html: icon(name, cls), style: "display:inline-flex" });

// ------------------------------------------------------------------ форматы (ru-RU, UTC — как в остальных панелях)
export const num = (x, d = 2) => (x == null || Number.isNaN(Number(x)) ? "—"
  : Number(x).toLocaleString("ru-RU", { maximumFractionDigits: d }));
export const usd = (x, d = 2) => (x == null || Number.isNaN(Number(x)) ? "—"
  : (Number(x) < 0 ? "−$" : "$") + Math.abs(Number(x)).toLocaleString("ru-RU", { minimumFractionDigits: d, maximumFractionDigits: d }));
export const pct = (x, d = 2) => (x == null ? "—" : num(x, d) + "%");
export const r3 = (x) => (x == null ? "—" : num(x, 3));
export function ts(x) {
  if (!x) return "—";
  let ms = typeof x === "string" ? Date.parse(x) : Number(x);
  if (!Number.isFinite(ms)) return String(x);
  if (ms < 1e12) ms *= 1000;
  return new Date(ms).toISOString().replace("T", " ").slice(0, 16) + "Z";
}
export function ago(x) {
  if (!x) return "—";
  let ms = typeof x === "string" ? Date.parse(x) : Number(x);
  if (!Number.isFinite(ms)) return "—";
  if (ms < 1e12) ms *= 1000;
  const s = Math.max(0, (Date.now() - ms) / 1000);
  if (s < 90) return Math.round(s) + " с назад";
  if (s < 5400) return Math.round(s / 60) + " мин назад";
  if (s < 129600) return Math.round(s / 3600) + " ч назад";
  return Math.round(s / 86400) + " дн назад";
}
export const ageSec = (s) => (s == null ? "—" : s < 90 ? Math.round(s) + " с" : s < 5400 ? Math.round(s / 60) + " мин"
  : s < 172800 ? num(s / 3600, 1) + " ч" : num(s / 86400, 1) + " дн");

// ------------------------------------------------------------------ состояния: цвет — только статус (правило DS)
const ST = {
  ok: ["ok", "в порядке"], succeeded: ["ok", "выполнено"], active: ["ok", "работает"], running: ["run", "выполняется"],
  connected: ["ok", "подключено"], acked: ["ok", "подтверждено"], confirmed_oos: ["ok", "подтверждено OOS"], on: ["ok", "включено"],
  ledger: ["info", "учёт ведётся"], registered: ["info", "зарегистрировано"], observing: ["info", "наблюдение"],
  queued: ["wait", "в очереди"], pending: ["wait", "ожидает"], sent: ["wait", "отправлено"], awaiting_approval: ["wait", "ждёт решения"],
  stale: ["wait", "устарело"], partial: ["wait", "частично"], not_running: ["wait", "не запущено"], not_installed: ["wait", "не установлено"],
  insufficient_sample: ["wait", "мало сделок"], insufficient_is: ["wait", "мало данных IS"], insufficient_data: ["wait", "мало данных"],
  no_data: ["vac", "нет данных"], planned: ["vac", "запланировано"], disabled: ["vac", "выключено"], off: ["vac", "выключено"],
  skipped: ["vac", "пропущено"], cancelled: ["vac", "отменено"], not_connected: ["vac", "не подключено"], unknown: ["vac", "неизвестно"],
  elsewhere: ["vac", "в другом разделе"], not_configured: ["vac", "не настроено"], none: ["vac", "нет"],
  failed: ["bad", "сбой"], error: ["bad", "ошибка"], timed_out: ["bad", "таймаут"], lost: ["bad", "потеряно"], unavailable: ["bad", "недоступно"],
  not_confirmed: ["bad", "не подтверждено"], rejected_in_sample: ["bad", "отклонено IS"], oos_reused: ["bad", "OOS уже использован"],
  stopped: ["bad", "остановлено"], disk_limit: ["bad", "лимит диска"], blocked: ["bad", "заблокировано"],
};
export function chip(status, label) {
  const s = String(status ?? "unknown");
  const [cls, ru] = ST[s] || ["", s];
  return el("span", { class: "chip " + cls, title: s }, label || ru);
}
export const dot = (cls) => el("span", { class: "dot " + (cls || "vac") });

// ------------------------------------------------------------------ строительные блоки (классы DS Phase 12)
export function card(title, ...kids) {
  return el("section", { class: "card" }, title ? el("h3", {}, ...[].concat(title)) : null, ...kids);
}
export function kpi(label, value, sub, cls) {
  return el("div", { class: cls || "" }, el("b", { class: "num" }, value ?? "—"), el("span", {}, label), sub ? el("span", {}, sub) : null);
}
export const kpis = (...items) => el("div", { class: "kpis" }, ...items);
export function row(label, value) { return el("div", { class: "row" }, el("span", {}, label), el("span", {}, value ?? "—")); }
export const rows = (...items) => el("div", { class: "rows" }, ...items);
export const note = (t, cls) => el("div", { class: "note" + (cls ? " " + cls : "") }, t);
export function table(cols, data, empty, opts = {}) {
  if (!data || !data.length) return el("div", { class: "m-na" }, empty || "нет записей");
  const head = el("tr", {}, ...cols.map((c) => el("th", { class: [c[2] ? "r" : "", c[3] || ""].join(" ").trim() || null }, c[0])));
  const body = data.map((r) => el("tr", opts.onRow ? { class: "row-link", title: "Открыть график сделки",
    onclick: (ev) => { if (!ev.target.closest("button,a,input,select,textarea")) opts.onRow(r); } } : {},
    ...cols.map((c) => el("td", { class: [c[2] ? "r num" : "", c[3] || ""].join(" ").trim() || null }, c[1](r)))));
  return el("div", { class: "tbl-wrap" + (opts.short ? " short" : "") }, el("table", { class: "tbl" }, el("thead", {}, head), el("tbody", {}, ...body)));
}
/** Блок без данных: статус сервера и причина — вместо нулей. */
export function unavailable(b, what) {
  if (b == null) return el("div", { class: "m-na" }, (what ? what + ": " : "") + "нет данных от сервера");
  if (b && typeof b === "object" && b.status && !["ok", "ledger"].includes(b.status))
    return el("div", { class: "m-na" }, chip(b.status), " ", b.reason || b.detail || "");
  return null;
}
export const isBad = (b) => b == null || (typeof b === "object" && b.status && !["ok", "ledger"].includes(b.status));
export const txt = (t) => el("pre", { class: "txt" }, t || "текст отсутствует");
export function kv(obj, labels = {}) {
  const items = Object.entries(obj || {}).filter(([, v]) => v !== undefined);
  if (!items.length) return el("div", { class: "m-na" }, "нет данных");
  return rows(...items.map(([k, v]) => row(labels[k] || k, typeof v === "object" && v !== null ? JSON.stringify(v) : String(v))));
}
// Свёрнутый блок: раскрытие переживает автообновление; content — узлы или функция (тогда загрузка при раскрытии).
const UNFOLDED = new Set();
export function fold(id, title, content) {
  const inner = el("div", { class: "fold-in" });
  const d = el("details", { class: "fold" }, el("summary", {}, title), inner);
  const fill = () => {
    if (typeof content !== "function") return;
    const f = content; content = null;
    inner.replaceChildren(empty("загрузка…"));
    Promise.resolve(f()).then((n) => inner.replaceChildren(...[n].flat()), (e) => inner.replaceChildren(empty("Не загрузилось: " + e.message)));
  };
  if (typeof content !== "function") inner.append(...[content].flat().filter(Boolean));
  d.open = UNFOLDED.has(id);
  if (d.open) fill();
  d.addEventListener("toggle", () => { if (d.open) { UNFOLDED.add(id); fill(); } else UNFOLDED.delete(id); });
  return d;
}
export function empty(text) { return el("div", { class: "m-na" }, text); }

// ------------------------------------------------------------------ API
export class ApiError extends Error { constructor(status, message) { super(message); this.status = status; } }
function bearer() { try { return sessionStorage.getItem("cp_token"); } catch { return null; } }
export async function api(path, opts = {}) {
  const o = { credentials: "same-origin", cache: "no-store", ...opts, headers: { ...(opts.headers || {}) } };
  const tok = bearer();
  if (tok) o.headers.Authorization = "Bearer " + tok;              // Telegram WebView: cookie может не дойти
  let r;
  try { r = await fetch(path, o); } catch { throw new ApiError(0, "нет связи с сервером"); }
  const j = await r.json().catch(() => ({ ok: false, error: "некорректный ответ сервера" }));
  if (r.status === 401) throw new ApiError(401, "нужен вход");
  if (r.status === 403) throw new ApiError(403, j.error || "доступно только владельцу");
  if (r.status === 404) throw new ApiError(404, j.error || "раздел не включён на этом сервере");
  if (!j.ok) throw new ApiError(r.status, j.error || "ошибка " + r.status);
  return j;
}
export function post(path, body, idem) {
  const headers = { "X-CP-Request": "1", "Content-Type": "application/json" };
  if (idem) headers["X-Idempotency-Key"] = idem;
  return api(path, { method: "POST", headers, body: JSON.stringify(body || {}) });
}

// Общий кэш ответов: разделы делят одни и те же запросы; повтор не раньше ttl (сервер — источник истины).
const CACHE = new Map();
export function load(path, ttl = 20000, force = false) {
  const c = CACHE.get(path);
  if (!force && c && (c.pending || Date.now() - c.at < ttl)) return c.pending || Promise.resolve(c.data);
  const p = api(path).then((d) => { CACHE.set(path, { at: Date.now(), data: d }); return d; })
    .catch((e) => { CACHE.delete(path); throw e; });
  CACHE.set(path, { at: c ? c.at : 0, data: c ? c.data : null, pending: p });
  return p;
}
export const invalidate = (prefix = "") => { for (const k of [...CACHE.keys()]) if (k.startsWith(prefix)) CACHE.delete(k); };
/** Несколько источников сразу: недоступный раздел превращается в {status:"unavailable"}, остальные показываются. */
export async function loadAll(map, force = false) {
  const keys = Object.keys(map);
  const res = await Promise.allSettled(keys.map((k) => load(map[k], 20000, force)));
  const out = {};
  res.forEach((r, i) => {
    out[keys[i]] = r.status === "fulfilled" ? r.value
      : { status: r.reason && r.reason.status === 404 ? "not_installed" : "unavailable", reason: r.reason ? r.reason.message : "ошибка",
          http: r.reason ? r.reason.status : 0 };
  });
  return out;
}

// ------------------------------------------------------------------ уведомления
export function toast(text, kind) {
  let box = $(".toast");
  if (!box) { box = el("div", { class: "toast", role: "status", "aria-live": "polite" }); document.body.append(box); }
  const t = el("div", { class: kind || "" }, text);
  box.append(t);
  setTimeout(() => t.remove(), kind === "bad" ? 9000 : 5000);
}
/** Команда серверу (задания корпорации): только официальные endpoints; результат — из ответа сервера. */
/** Перечитать данные раздела с сервера, сохранив прокрутку (после любого действия владельца). */
export function refresh() { invalidate("/api/"); window.dispatchEvent(new Event("cp:refresh")); }
/** Кнопка недоступна, пока сервер не ответил: повторный клик не создаёт второе действие. */
export async function busy(btn, fn) {
  if (btn) { if (btn.disabled) return null; btn.disabled = true; btn.setAttribute("aria-busy", "true"); }
  try { return await fn(); } finally { if (btn) { btn.disabled = false; btn.removeAttribute("aria-busy"); } }
}
export async function launch(kind, label, btn) {
  return busy(btn, async () => {
    try {
      const j = await post("/api/corp/research", { kind }, "pl-" + kind + "-" + Date.now());
      toast(`${label || kind}: ${j.duplicate ? "такое задание уже выполняется" : "поставлено в очередь"} (${j.workflow_id})`, j.duplicate ? "warn" : "ok");
      refresh();
      return j;
    } catch (e) { toast(`${label || kind}: не запущено — ${e.message}`, "bad"); return null; }
  });
}

/** Ссылки в 3D-клиент команды CryptoPilot 3D (тот же origin и сессия, отдельная страница без повторного входа). */
export const HQ_URL = (mode) => "/3d/app.html?mode=" + encodeURIComponent(mode);
