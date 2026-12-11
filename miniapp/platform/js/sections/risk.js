// Risk Management — лимиты сервера (risk-gate), лимиты виртуальных счетов, волатильность и издержки по инструментам
// (отчёт рыночного отдела), отказы risk-gate, просадки, аварийная остановка торгового отдела MT5.
// Лимиты здесь только показываются: изменить их из платформы нельзя.
import { el, card, chip, num, usd, ts, table, unavailable, isBad, loadAll, empty, kpi, kpis, note, row, rows, post, toast, refresh, busy } from "../core.js";

const LIM_RU = { max_daily_loss_usdt: "Дневной убыток, не более (USDT)", max_position_usdt: "Позиция, не более (USDT)",
  max_open_positions: "Открытых позиций, не более", max_data_age_sec: "Возраст данных, не более (с)", max_risk_per_trade_pct: "Риск на сделку, % капитала",
  max_total_risk_pct: "Суммарный риск, %", min_rr: "Минимальное отношение прибыль/риск", fee_rate: "Ставка комиссии в расчётах",
  max_price_deviation_pct: "Отклонение цены от эталона, %", dedup_window_sec: "Окно защиты от повторов (с)", exchange_equity_usdt: "Капитал биржевого счёта (USDT)" };

// Аварийная остановка MT5 выполняется только на ПК владельца: сводка идёт в одну сторону (ПК → сервер), у платформы
// нет канала к терминалу. Кнопки «остановить» здесь нет намеренно — показываем точные локальные команды.
// String.raw: в обычной строке JS «\U», «\a», «\S» теряют обратную косую черту, и команда не копируется как есть
const MT5_DIR = String.raw`C:\Users\apkar\cp-platform`;
const MT5_PY = String.raw`C:\Users\apkar\cp-mt5-venv\Scripts\python.exe scripts\mt5_trading.py`;
function mt5StopHelp() {
  const cmdRow = (what, cmd, why) => el("div", { class: "cmd" }, el("b", {}, what), el("span", { class: "note" }, " — " + why), el("code", { class: "mono" }, cmd));
  return el("div", { class: "mt" },
    el("div", { class: "h4" }, "Как остановить торговый отдел MT5"),
    note("С веб-платформы остановить отдел MT5 сейчас нельзя: связь только односторонняя (ПК → сервер). Остановка — на ПК владельца, в PowerShell, из папки " + MT5_DIR + ":"),
    el("div", { class: "cmds" },
      cmdRow("Прекратить новые заявки", MT5_PY + " deactivate", "работает и без запущенного терминала MT5"),
      cmdRow("Аварийная остановка", MT5_PY + " stop", "закрывает позиции отдела; нужен запущенный терминал MT5"),
      cmdRow("Снять аварийную остановку", MT5_PY + " release-stop", "только осознанным решением владельца"),
      cmdRow("Убрать автозапуск", MT5_PY + " remove-autostart", "цикл не стартует при входе в Windows")));
}

function internalStop(ks) {
  if (isBad(ks)) return card("Внутренний брокерский контур: аварийная остановка", unavailable(ks));
  const on = ks.internal === "on";
  const b = el("button", { class: "danger sm" }, "Остановить внутренний контур");
  b.onclick = (ev) => busy(ev.currentTarget, async () => {
    if (!confirm("Включить аварийную остановку внутреннего контура? Новые операции брокерского агента будут запрещены до снятия (BROKER_KILLSWITCH_RESET=1 в .env и перезапуск).")) return;
    try { const r = await post("/api/owner/killswitch", {}); toast(r.note || "Остановлено", "ok"); } catch (e) { toast("Не выполнено: " + e.message, "bad"); }
    refresh();
  });
  return card(["Внутренний брокерский контур: аварийная остановка", on ? chip("stopped", "ВКЛЮЧЕНА") : chip("ok", "не включена")],
    note("Действует на сервере сразу. Снятие — только осознанно: BROKER_KILLSWITCH_RESET=1 в .env и перезапуск. Торговый отдел MT5 этой кнопкой не останавливается — см. команды ниже.", "mt"),
    on ? null : el("div", { class: "btnrow" }, b));
}

export async function render(box, { force }) {
  const d = await loadAll({ lim: "/api/admin/limits", rej: "/api/admin/rejections?limit=100", intel: "/api/owner/intel?tf=1h", ks: "/api/owner/killswitch" }, force);
  const lim = isBad(d.lim) ? null : d.lim.limits;
  const rej = isBad(d.rej) ? null : d.rej.rejections || [];
  const intel = isBad(d.intel) ? null : d.intel;
  const paper = intel && !isBad(intel.paper) ? intel.paper : null;
  const pl = paper && paper.main && paper.main.limits;
  const risk = intel && intel.market_report && !isBad(intel.market_report) ? intel.market_report.risk : null;
  const desk = intel && intel.mt5 && intel.mt5.desk && intel.mt5.desk.contract ? intel.mt5.desk : null;
  const blocked = desk ? (desk.decisions || []).filter((x) => x.outcome === "blocked") : [];
  const byCode = {};
  for (const r of rej || []) byCode[r.code] = (byCode[r.code] || 0) + 1;

  box.replaceChildren(
    kpis(kpi("Risk-gate сервера", lim ? (lim.configured ? "настроен" : "не настроен") : "—", lim && !lim.configured ? "не заданы: " + (lim.missing || []).join(", ") : "лимиты из конфигурации сервера", lim ? (lim.configured ? "ok" : "bad") : ""),
      kpi("Дневной убыток ≤", lim ? usd(lim.max_daily_loss_usdt, 0) : "—"), kpi("Позиция ≤", lim ? usd(lim.max_position_usdt, 0) : "—"),
      kpi("Открытых позиций ≤", lim ? String(lim.max_open_positions ?? "—") : "—"), kpi("Возраст данных ≤", lim && lim.max_data_age_sec != null ? lim.max_data_age_sec + " с" : "—"),
      kpi("Отказы risk-gate (последние)", rej ? String(rej.length) : "—", Object.entries(byCode).slice(0, 3).map(([k, v]) => `${k} ${v}`).join(" · "))),
    el("div", { class: "g g2" },
      card("Лимиты risk-gate (только просмотр)", lim ? rows(...Object.entries(LIM_RU).filter(([k]) => lim[k] !== undefined).map(([k, t]) => row(t, lim[k] == null ? "не задано" : num(lim[k], 4)))) : unavailable(d.lim),
        note("Финансовые лимиты меняются только в конфигурации сервера владельцем; платформа их не увеличивает.", "mt")),
      card("Виртуальные счета: лимиты и просадка", paper ? rows(
        ...(pl ? [row("Капитал (вирт.)", usd(pl.capital_usd)), row("Дневной убыток ≤", usd(pl.daily_loss_usd)), row("Позиция ≤", usd(pl.max_position_usd)),
          row("Открытых позиций ≤", String(pl.max_open)), row("Возраст котировки ≤", pl.max_quote_age_sec + " с")] : [row("Лимиты", "нет данных")]),
        ...["main", "experimental"].filter((b) => paper[b]).map((b) => row("Макс. просадка · " + (paper[b].label || b), num(paper[b].max_drawdown_pct, 3) + "%")))
        : unavailable(intel && intel.paper, "виртуальные счета"))),
    card("Волатильность и издержки по инструментам (отчёт рыночного отдела)", risk ? el("div", {},
      table([["инструмент", (r) => r.s], ["статус", (r) => chip(r.status)], ["ATR 1h, %", (r) => num(r.atr_pct_1h, 3), 1],
        ["годовая волатильность", (r) => (r.realized_vol_annual == null ? "—" : num(r.realized_vol_annual * 100, 1) + "%"), 1],
        ["издержки круга, %", (r) => num(r.round_trip_cost_pct, 3), 1], ["издержки / ATR", (r) => num(r.cost_in_atr, 2), 1],
        ["потеря на 1 ATR при макс. позиции", (r) => usd(r.loss_at_1atr_on_max_position_usd), 1]], Object.entries(risk.per_symbol || {}).map(([s, v]) => ({ s, ...v }))),
      el("ul", {}, ...(risk.notes || []).map((n) => el("li", { class: "note" }, n)))) : empty("оценка рисков появится после обзора рынка (Trading Terminal → «Запустить обзор»)")),
    el("div", { class: "g g2" },
      internalStop(d.ks),
      card("Торговый отдел MT5: аварийная остановка и отказы", desk ? el("div", {}, rows(
        row("Аварийная остановка", !desk.kill_switch ? "нет данных" : desk.kill_switch.engaged ? chip("stopped", "ВКЛЮЧЕНА") : chip("ok", "не включена")),
        row("Режим", desk.mode || "—"), row("Отправлено демо-заявок", desk.orders_sent_total != null ? String(desk.orders_sent_total) : "нет данных")),
        table([["время", (r) => ts(r.ts_ms)], ["роль", (r) => r.agent], ["код", (r) => r.code || ""], ["причина", (r) => r.reason]], blocked.slice(0, 30), "отказов нет", { short: true }))
        : empty("торговый отдел MT5 ещё не запускался или сводка не выгружена"),
        mt5StopHelp()),
      card("Отказы risk-gate (последние)", rej ? table([["время", (r) => ts(r.ts)], ["канал", (r) => r.channel], ["действие", (r) => r.action], ["инструмент", (r) => r.symbol || ""],
        ["код", (r) => chip("blocked", r.code)], ["причина", (r) => r.reason]], rej.slice(0, 50), "отказов не было", { short: true }) : unavailable(d.rej))),
  );
}
