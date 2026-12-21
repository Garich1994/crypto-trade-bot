// Источник монет для «Рынка» и «Анализа»: Kraken (Топ-N, виртуальные фьючерсы агентов), Gemini (виртуальный счёт) или
// Alpaca Paper (заявки на paper-счёте Alpaca, деньги демонстрационные). У демосчетов («Сделки») своего счёта Kraken нет:
// там выбор только между Gemini и Alpaca (`spot`). Выбор запоминается в браузере.
import { el } from "./core.js";

const SPOT_KEY = "cp.venue.v1", KEY = "cp.venue.v2";
export const SPOT = { gemini: "Gemini", alpaca: "Alpaca" };
export const VENUES = { kraken: "Kraken", ...SPOT };

export function venue(spot = false) {
  let v = null;
  try { v = localStorage.getItem(spot ? SPOT_KEY : KEY); } catch { v = null; }
  return v && Object.hasOwn(spot ? SPOT : VENUES, v) ? v : spot ? "gemini" : "kraken";
}

export function setVenue(v, spot = false) {
  if (!Object.hasOwn(VENUES, v)) return;
  try {
    if (!spot) localStorage.setItem(KEY, v);
    if (Object.hasOwn(SPOT, v)) localStorage.setItem(SPOT_KEY, v);
  } catch { /* приватный режим браузера */ }
}

// Параметр запроса к API: для Gemini — без параметра (как раньше).
export const vq = (v, sep = "?") => (v === "gemini" ? "" : `${sep}venue=${v}`);

export function venueBar(cur, info, spot = false) {
  return el("div", { class: "seg venue" }, ...Object.entries(spot ? SPOT : VENUES).map(([k, t]) => {
    const i = (info || {})[k];
    const fee = i && i.taker_pct != null ? ` · комиссия ${String(i.taker_pct).replace(".", ",")}%` : "";
    const b = el("button", { "aria-pressed": String(k === cur), title: (i ? i.kind : t) + fee }, t);
    b.onclick = () => { setVenue(k, spot); window.dispatchEvent(new HashChangeEvent("hashchange")); };
    return b;
  }));
}

// Поиск по монете: BTC, btc/usd, BTC-USD — по началу или части имени.
export const coinQuery = (s) => s.trim().toUpperCase().replace(/[-/ ]?USDT?$/, "");
