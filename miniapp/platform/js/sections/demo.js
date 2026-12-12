// Демосчёт выбранной площадки: позиции, сделки, результат до и после комиссий, точность сценариев.
// Gemini — виртуальный счёт контура `signals` (цены и стакан Gemini, комиссия Gemini, проскальзывание, реальных заявок
// нет). Alpaca — paper-счёт Alpaca: заявки настоящие, деньги демонстрационные, комиссия по тарифу Alpaca.
import { el, num, usd, ts, load, post, toast, invalidate, busy, table, empty } from "../core.js";
import { venue, vq, venueBar } from "../venue.js";

const px = (x) => (x == null ? "—" : num(x, Math.abs(x) >= 100 ? 2 : 6));
const money = (x) => (x == null ? el("span", { class: "muted" }, "—") : el("span", { class: x > 0 ? "up" : x < 0 ? "down" : "" }, usd(x)));
const rerender = () => window.dispatchEvent(new HashChangeEvent("hashchange"));
const RULE = { trend_pullback: "Trend Pullback", breakout: "Breakout", baseline_ema_cross: "EMA-cross", range_reversal: "Range Reversal",
  mtf15_pullback: "v1 15M", manual: "вручную", trend_btc_eth_w28: "Тренд BTC/ETH (R4)" };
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

// Проверка вперёд R4: тренд BTC/ETH (docs/METHODS_R4_PREREG.md, часть B) — отдельный бюджет, решение раз в неделю.
const R4ST = { in: "в рынке", out: "вне рынка", pending: "заявка на сверке" };
const R4ACT = { open: "открыта", close: "закрыта", hold: "без изменений (в рынке)", stay_out: "без изменений (вне рынка)" };
const R4STATUS = { done: "исполнено", missed: "пропущено", pending: "ждёт исполнения" };
const pct = (x) => (x == null ? "—" : (x > 0 ? "+" : "") + num(x * 100, 2) + "%");
function trendCard(tr, V) {
  if (!tr) return null;
  if (tr.error) return el("section", { class: "card" }, el("h3", {}, tr.title), el("div", { class: "muted" }, "Нет данных: " + tr.error));
  const close = closeBtn(V);
  const coins = table([
    ["Монета", (c) => el("b", {}, c.coin)], ["Состояние", (c) => R4ST[c.state] || c.state],
    ["Доходность за 28 дней", (c) => pct(c.ret28), 1], ["Воскресенье", (c) => (c.sun_ms ? ts(c.sun_ms) : "—")],
    ["Вход", (c) => px(c.position && c.position.entry), 1], ["Сейчас", (c) => px(c.position && c.position.mark_bid), 1],
    ["До комиссий", (c) => money(c.position && c.position.gross_usd), 1], ["После", (c) => money(c.position && c.position.net_usd), 1],
    ["", (c) => (c.position ? close({ position_id: c.position.position_id, base: c.coin, status: "open" }) : "")]], tr.coins, "");
  const p = tr.pnl || {}, b = tr.bench;
  const kp = (label, val, cls) => el("div", { class: "kp " + (cls || "") }, el("b", {}, val), el("span", {}, label));
  const sg = (x) => (x == null ? "" : x > 0 ? "ok" : x < 0 ? "bad" : "");
  const res = el("div", { class: "top-kpis" },
    kp("правило: до комиссий", p.gross_usd == null ? "—" : usd(p.gross_usd), sg(p.gross_usd)),
    kp("правило: после комиссий", p.net_usd == null ? "—" : usd(p.net_usd), sg(p.net_usd)),
    kp("BTC/ETH 50/50 без изменений: до комиссий", b && b.gross_usd != null ? usd(b.gross_usd) : "—", sg(b && b.gross_usd)),
    kp("50/50: после комиссий", b && b.net_usd != null ? usd(b.net_usd) : "—", sg(b && b.net_usd)),
    kp("комиссии правила (закрытые и открытые)", p.fees_total_usd == null ? "—" : usd(p.fees_total_usd)));
  const dec = table([["Неделя", (d) => ts(d.week_ms)], ["Монета", (d) => d.coin], ["28 дней", (d) => pct(d.ret28), 1],
    ["Решение", (d) => (d.action ? R4ACT[d.action] || d.action : R4STATUS[d.status] || d.status)],
    ["Пояснение", (d) => d.detail || ""]], (tr.decisions || []).slice(0, 8), "Решений пока нет");
  const when = el("div", {}, "Последнее решение: " + (tr.last_decision_ms ? ts(tr.last_decision_ms) : "ещё не было")
    + " · следующее: " + ts(tr.next_decision_ms) + " · начало сравнения: " + (tr.start_week_ms ? ts(tr.start_week_ms) : "после первой исполненной недели"));
  return el("section", { class: "card" }, el("h3", {}, tr.title),
    el("div", { class: "r4note" }, tr.hypothesis),
    tr.configured ? null : el("div", { class: "muted" }, "Исполнение на этой площадке: " + (tr.text || "недоступно")),
    tr.auto_exec ? null : el("div", { class: "muted" }, "Автоторговля выключена: состояние считается, новые позиции правилом не открываются; выход из рынка по правилу и ручное закрытие работают."),
    coins, res, when, el("small", { class: "muted" }, tr.rule + (b ? " " + b.text + "." : "")),
    el("h4", {}, "Решения по неделям"), dec);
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
    trendCard(d.trend, V),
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
