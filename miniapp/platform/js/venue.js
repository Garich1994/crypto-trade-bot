// Площадка терминала: Gemini (виртуальный счёт, симулятор) или Alpaca Paper (заявки на paper-счёте Alpaca, деньги
// демонстрационные). Выбор общий для экранов «Рынок», «Агенты», «Демосчёт» и запоминается в браузере.
import { el } from "./core.js";

const KEY = "cp.venue.v1";
export const VENUES = { gemini: "Gemini · виртуальный счёт", alpaca: "Alpaca Paper" };

export function venue() {
  let v = null;
  try { v = localStorage.getItem(KEY); } catch { v = null; }
  return v && Object.hasOwn(VENUES, v) ? v : "gemini";
}

export function setVenue(v) {
  if (!Object.hasOwn(VENUES, v)) return;
  try { localStorage.setItem(KEY, v); } catch { /* приватный режим браузера */ }
}

// Параметр запроса к API: для Gemini — без параметра (как раньше).
export const vq = (v, sep = "?") => (v === "alpaca" ? `${sep}venue=alpaca` : "");

export function venueBar(cur, info) {
  return el("div", { class: "tfs venue" }, el("b", {}, "Площадка:"), ...Object.entries(VENUES).map(([k, t]) => {
    const i = (info || {})[k];
    const fee = i && i.taker_pct != null ? ` · комиссия ${String(i.taker_pct).replace(".", ",")}%` : "";
    const b = el("button", { class: "sm", "aria-pressed": String(k === cur), title: i ? i.kind : "" }, t + fee);
    b.onclick = () => { setVenue(k); window.dispatchEvent(new HashChangeEvent("hashchange")); };
    return b;
  }));
}
