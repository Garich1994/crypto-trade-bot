// Демосчёт выбранной площадки: позиции, сделки, результат до и после комиссий, точность сценариев.
// Gemini — виртуальный счёт контура `signals` (цены и стакан Gemini, комиссия Gemini, проскальзывание, реальных заявок
// нет). Alpaca — paper-счёт Alpaca: заявки настоящие, деньги демонстрационные, комиссия по тарифу Alpaca.
import { el, num, usd, ts, load, post, toast, invalidate, busy, table, empty } from "../core.js";
import { venue, vq, venueBar } from "../venue.js";

const px = (x) => (x == null ? "—" : num(x, Math.abs(x) >= 100 ? 2 : 6));
const money = (x) => (x == null ? el("span", { class: "muted" }, "—") : el("span", { class: x > 0 ? "up" : x < 0 ? "down" : "" }, usd(x)));
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));
const RULE = { trend_pullback: "Trend Pullback", breakout: "Breakout", baseline_ema_cross: "EMA-cross", range_reversal: "Range Reversal",
  mtf15_pullback: "v1 15M", manual: "вручную" };
const ATT = { opened: "открыта", closed: "закрыта", rejected: "отклонена", cancelled: "отменена", claimed: "исполняется" };
const PST = { pending: "заявка ждёт исполнения", unknown: "сверка заявки", closing: "закрывается", closing_unknown: "сверка закрытия" };
const rule = (t) => (RULE[t.strategy] || t.strategy) + (t.tf ? " " + t.tf.toUpperCase() : "");
const coin = (s) => s.split("/")[0].replace(/USD$/, "");

export function autoSwitch(ax) {
  const btn = el("button", { class: ax.enabled ? "" : "primary" }, ax.enabled ? "Выключить автоторговлю" : "Включить автоторговлю");
  btn.disabled = Boolean(ax.locked);
  btn.onclick = () => busy(btn, async () => {
    const on = !ax.enabled;
    if (!window.confirm(on ? "Включить автоматическую демоторговлю? Gemini — виртуальные сделки; Alpaca — заявки на paper-счёте (деньги демонстрационные)."
      : "Выключить автоматическую демоторговлю? Открытые позиции продолжат закрываться по стопу и цели.")) return;
    try {
      await post("/api/owner/analysis/auto-exec", { enabled: on });
      toast(on ? "Автоторговля включена" : "Автоторговля выключена", "ok");
      invalidate("/api/owner/"); rerender();
    } catch (e) { toast(e.message, "bad"); }
  });
  return el("div", { class: "switch card" }, el("span", {}, "Автоторговля (демо):"),
    el("span", { class: "state " + (ax.enabled ? "up" : "muted") }, ax.enabled ? "включена" : "выключена"), btn,
    el("small", { class: "muted" }, ax.text || ""));
}

function closeBtn(V) {
  return (p) => {
    if (p.status && p.status !== "open") return el("small", { class: "muted" }, PST[p.status] || p.status);
    const b = el("button", { class: "sm" }, "Закрыть");
    b.onclick = () => busy(b, async () => {
      if (!window.confirm(`Закрыть демопозицию ${p.base} по рынку?`)) return;
      try {
        const r = await post("/api/owner/terminal/close", { position_id: p.position_id, venue: V });
        toast(r.pnl_usd == null ? `Заявка на закрытие ${p.base} отправлена` : `Позиция ${p.base} закрыта: ${usd(r.pnl_usd)}`,
          r.pnl_usd == null || r.pnl_usd >= 0 ? "ok" : "bad");
        invalidate("/api/owner/terminal/"); rerender();
      } catch (e) { toast(e.message, "bad"); }
    });
    return b;
  };
}

export async function render(box, { force }) {
  const V = venue();
  const d = await load("/api/owner/terminal/demo" + vq(V), 30000, force);
  const a = d.account, t = d.totals;
  const info = (d.venues || {})[V] || {};
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  const sgn = (x) => (x > 0 ? "ok" : x < 0 ? "bad" : "");
  const br = a.broker;
  const head = V === "alpaca"
    ? [kp("paper-счёт Alpaca: средства", br ? usd(br.equity, 0) : "—"),
      kp("открытые: результат после комиссий", usd(a.unrealized_usd), sgn(a.unrealized_usd))]
    : [kp("баланс с открытыми позициями", usd(a.equity_usd, 0)), kp("свободно", usd(a.cash_usd, 0))];
  const kpis = el("div", { class: "top-kpis" }, ...head,
    kp("результат до комиссий (анализ)", usd(t.gross_usd), sgn(t.gross_usd)),
    kp("результат после комиссий (счёт)", usd(t.net_usd), sgn(t.net_usd)),
    kp("комиссии закрытых сделок", usd(t.fees_usd)),
    kp("сделок · прибыльных до комиссий", `${t.trades} · ${t.wins_gross}`),
    kp("открыто сейчас", String(d.open.length)));
  const open = table([
    ["Монета", (p) => el("b", {}, p.base)], ["Правило", rule], ["Вход", (p) => px(p.entry), 1], ["Стоп", (p) => px(p.stop), 1],
    ["Цель", (p) => px(p.take), 1], ["Сейчас", (p) => px(p.mark_bid), 1], ["Результат", (p) => money(p.unrealized_usd), 1],
    ["Открыта", (p) => ts(p.opened_at)], ["", closeBtn(V)]], d.open, "Открытых позиций нет");
  const closed = table([
    ["Монета", (p) => el("b", {}, p.base)], ["Правило", rule], ["Вход", (p) => px(p.entry), 1], ["Выход", (p) => px(p.exit), 1],
    ["До комиссий", (p) => money(p.gross_usd), 1], ["Комиссии", (p) => usd(p.fees_usd), 1], ["После", (p) => money(p.net_usd), 1],
    ["R", (p) => (p.r_gross == null ? "—" : num(p.r_gross, 2)), 1], ["Закрыта", (p) => ts(p.closed_at)]],
    d.closed, "Закрытых сделок пока нет");
  const by = table([["Правило", (b) => b.name], ["Сделок", (b) => String(b.trades), 1], ["Прибыльных до комиссий", (b) => String(b.wins_gross), 1],
    ["До комиссий", (b) => money(b.gross_usd), 1], ["После", (b) => money(b.net_usd), 1]], d.by_strategy, "Сделок пока нет");
  const acc = table([
    ["Правило", (r) => RULE[r.strategy] || r.strategy], ["ТФ", (r) => r.tf.toUpperCase()], ["Направление", (r) => r.direction.toUpperCase()],
    ["Сценариев", (r) => String(r.n), 1], ["Завершено", (r) => String(r.closed), 1],
    ["Цель достигнута", (r) => (r.closed ? num((r.targets / r.closed) * 100, 0) + "%" : "—"), 1],
    ["Средний R до комиссий", (r) => (r.closed ? num(r.r_gross / r.closed, 2) : "—"), 1],
    ["после", (r) => (r.closed ? num(r.r_net / r.closed, 2) : "—"), 1]],
    (d.accuracy || []).filter((r) => r.n), "Сценариев пока нет");
  const att = table([["Время", (x) => ts(x.created_at_ms)], ["Монета", (x) => coin(x.symbol)], ["Правило", rule],
    ["Статус", (x) => ATT[x.status] || x.status], ["Пояснение", (x) => x.detail || ""]], (d.attempts || []).slice(0, 20), "Попыток пока нет");
  const venueNote = V === "alpaca" ? el("section", { class: "card" }, el("h3", {}, "Площадка Alpaca Paper"),
    el("div", {}, (info.configured ? "Исполнение: " : "Исполнение не настроено: ") + (info.text || "")),
    el("div", { class: "muted" }, info.fee_source || ""), el("div", { class: "muted" }, info.fee_note || ""),
    a.broker_error ? el("div", { class: "muted" }, a.broker_error) : null) : null;
  box.replaceChildren(el("div", { class: "tm" }, venueBar(V, d.venues), kpis, autoSwitch(d.auto_exec), venueNote,
    el("section", { class: "card" }, el("h3", {}, "Открытые позиции"), open),
    el("section", { class: "card" }, el("h3", {}, "Закрытые сделки"), closed),
    el("section", { class: "card" }, el("h3", {}, "По правилам"), by),
    el("section", { class: "card" }, el("h3", {}, "Точность анализа: все сценарии (без денег, по последующим свечам)"), acc,
      el("small", { class: "muted" }, "Сценарий завершён: достигнута цель, стоп или прошло 48 свечей. Вывод о правиле — не раньше 100 завершённых.")),
    el("section", { class: "card" }, el("h3", {}, "Попытки демосделок"), att),
    el("div", { class: "muted" }, d.note), a.unmarked && a.unmarked.length
      ? el("div", { class: "muted" }, "Без оценки по рынку (нет свежей котировки): " + a.unmarked.join(", ")) : null,
    d.open.length || d.closed.length ? null : empty("Сделок на этой площадке пока нет")));
  return null;
}
