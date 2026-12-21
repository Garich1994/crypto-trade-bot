// CryptoPilot AI — единая платформа владельца. Вход — та же серверная сессия (Telegram Login Widget или Mini App);
// после входа владельца открывается терминал: «Рынок», «Сделки», «Журнал», «Анализ», «Настройки»; разделы корпорации — внутри «Настроек». 3D Headquarters и Professional Terminal — клиент
// команды CryptoPilot 3D (/3d/), та же сессия. Старый интерфейс Telegram Mini App — совместимый режим /tg.
import { $, el, icon, api, post, toast, HQ_URL, ApiError } from "./core.js";

export const SECTIONS = [
  { id: "market", title: "Рынок", icon: "chart", grp: "Терминал" },
  { id: "demo", title: "Сделки", icon: "list", grp: "Терминал" },
  { id: "journal", title: "Журнал", icon: "layers", grp: "Терминал" },
  { id: "agents", title: "Анализ", icon: "pulse", grp: "Терминал" },
  { id: "settings", title: "Настройки", icon: "sliders", grp: "Терминал" },
  { id: "trade", title: "Сделка", icon: "chart", grp: "Терминал", parent: "demo", live: true },
  { id: "command", title: "Executive Command Center", short: "Command Center", icon: "grid", grp: "Корпорация",
    sub: "Состояние корпорации, капитал виртуальных контуров, исследования, сотрудники и то, что требует решения владельца." },
  { id: "hq", title: "3D Headquarters", short: "3D HQ", icon: "building", grp: "Корпорация",
    sub: "Виртуальная штаб-квартира команды CryptoPilot 3D: этажи, сотрудники и их работа по реальным событиям сервера." },
  { id: "analysis", title: "Chart Analysis", short: "Analysis", icon: "pulse", grp: "Рынки",
    sub: "Анализ графиков BTC, ETH, SOL, XRP, DOGE на 5M–1D: уровни, паттерны, решение LONG / WAIT с входом, стопом и целью, история и демоторговля." },
  { id: "terminal", title: "Trading Terminal", short: "Terminal", icon: "chart", grp: "Рынки",
    sub: "Графики из личного хранилища (только закрытые свечи), котировки и Professional Terminal 3D-команды." },
  { id: "markets", title: "Global Markets", short: "Markets", icon: "layers", grp: "Рынки",
    sub: "Официальные ряды по классам активов, межрыночные связи, макро, новости, on-chain и арбитраж." },
  { id: "desk", title: "Trading Desk", short: "Desk", icon: "briefcase", grp: "Рынки",
    sub: "Контуры исполнения (internal paper, experimental, MT5 Demo, Alpaca Paper), торговый отдел MT5, решения и риск." },
  { id: "lab", title: "Alpha Discovery Lab", short: "Lab", icon: "flask", grp: "Исследования",
    sub: "Strategy Lab и исследования на истории MT5: гипотезы, проверки вне выборки, отклонённые стратегии, наблюдение." },
  { id: "finance", title: "Portfolio & Finance", short: "Finance", icon: "wallet", grp: "Исследования",
    sub: "Виртуальные счета: капитал, результат, комиссии, просадка, позиции и закрытые сделки. Реальных денег нет." },
  { id: "corp", title: "Corporate Intelligence", short: "Intelligence", icon: "users", grp: "Корпорация",
    sub: "Сотрудники по отделам, задачи, передачи результатов, отчёты отделов и живой поток событий." },
  { id: "risk", title: "Risk Management", short: "Risk", icon: "shield", grp: "Управление",
    sub: "Лимиты, отказы risk-gate, волатильность и издержки, просадка, аварийная остановка торгового отдела." },
  { id: "control", title: "Control Center", short: "Control", icon: "sliders", grp: "Управление",
    sub: "Здоровье сервера, планировщик, источники и права, одобрения, запуск заданий, аудит, совместимые режимы." },
];
// Разделы корпорации открываются из «Настроек»
SECTIONS.forEach((s) => { s.corp = s.grp !== "Терминал"; });
const BY_ID = Object.fromEntries(SECTIONS.map((s) => [s.id, s]));
const MODULES = {};
const ctx = { me: null, cfg: null, timer: 0, cleanup: null, gen: 0 };

// ------------------------------------------------------------------ вход
window.onTGAuth = async (user) => {                                    // Telegram Login Widget (data-onauth)
  if (!(user && user.id)) return;
  try {
    const d = await post("/api/auth/telegram", user);                  // подпись виджета проверяет сервер
    try { if (d.token) sessionStorage.setItem("cp_token", d.token); } catch { /* без хранилища — cookie */ }
    location.hash = "#/market";
    start();
  } catch (e) { toast("Вход не выполнен: " + e.message, "bad"); }
};

function gate(kind) {
  const root = $("#root");
  root.className = "boot"; root.removeAttribute("aria-busy");
  const facts = el("div", { class: "facts" },
    el("span", { html: icon("shield", "sm") + " Вход через Telegram, серверная сессия; ключи и пароли платформа не запрашивает" }),
    el("span", { html: icon("info", "sm") + " Реальных денег, торговых ключей и Live Trading нет; демо-контуры — только по решению владельца" }));
  const box = el("div", { class: "gate card" },
    el("div", { class: "brand" }, el("span", { class: "mark" }, "CP"), el("div", {}, el("b", {}, "CryptoPilot AI"), el("small", {}, "Investment Corporation"))));
  if (kind === "login") {
    box.append(el("h1", {}, "Executive Command Center"),
      el("p", {}, "Единая платформа корпорации: командный центр, 3D Headquarters, торговый терминал, глобальные рынки, торговый отдел, лаборатория стратегий, финансы, риск и управление."));
    const slot = el("div", { class: "login", id: "tg-login" });
    box.append(slot);
    if (ctx.cfg && ctx.cfg.bot_username) {
      const sc = document.createElement("script");
      sc.async = true; sc.src = "https://telegram.org/js/telegram-widget.js?22";
      sc.setAttribute("data-telegram-login", ctx.cfg.bot_username); sc.setAttribute("data-size", "large");
      sc.setAttribute("data-userpic", "false"); sc.setAttribute("data-onauth", "onTGAuth(user)"); sc.setAttribute("data-request-access", "write");
      slot.append(sc);
    } else {
      slot.append(el("div", { class: "note warn" }, "Вход через сайт на этом сервере не настроен (нет имени бота). Откройте приложение из Telegram-бота."));
    }
    box.append(el("div", { class: "note" }, "Пользователи Telegram-бота: ", el("a", { href: "/tg" }, "совместимый режим Telegram Mini App"), "."), facts);
  } else {
    box.append(el("h1", {}, "Доступ владельца"),
      el("p", {}, "Платформа корпорации открывается только владельцу. Ваш личный кабинет (сканер, бумажный счёт, журнал, алерты) — в режиме Telegram Mini App."),
      el("div", { class: "btnrow" }, el("a", { class: "btn primary", href: "/tg" }, "Открыть личный кабинет"),
        el("button", { onclick: logout }, "Выйти")), facts);
  }
  root.replaceChildren(box);
}

async function logout() {
  try { await post("/api/auth/logout", {}); } catch { /* сессия уже недействительна */ }
  try { sessionStorage.removeItem("cp_token"); } catch { /* нет хранилища */ }
  location.hash = ""; start();
}

// ------------------------------------------------------------------ оболочка
function toggleTheme() {
  const t = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  document.documentElement.dataset.theme = t;
  try { localStorage.setItem("cp.theme", t); } catch { /* нет хранилища */ }
  render(true);                                                        // графики берут цвета темы при построении
}

function frame() {
  const tab = (s) => el("a", { href: "#/" + s.id, "data-id": s.id, html: icon(s.icon, "lg") + `<span>${s.title}</span>` });
  const top = el("header", { class: "top" },
    el("a", { class: "brand", href: "#/market", "aria-label": "CryptoPilot AI" }, el("span", { class: "mark" }, "CP"), el("b", {}, "CryptoPilot")),
    el("nav", { class: "nav", "aria-label": "Разделы" }, ...SECTIONS.filter((s) => !s.corp && !s.parent).map(tab)),
    el("span", { class: "grow" }),
    el("span", { class: "chip", title: "Реальных денег и Live Trading нет" }, "демо"));
  const main = el("main", { class: "view", id: "view", tabindex: "-1" });
  const root = $("#root"); root.className = ""; root.removeAttribute("aria-busy");
  root.replaceChildren(el("div", { class: "app" }, top, main));
}

function header(s, acts) {
  const line = el("span", { class: "status-line" }, "загрузка…");
  const reload = el("button", { class: "ghost icon", title: "Обновить", "aria-label": "Обновить", onclick: () => render(true), html: '<svg class="ic" viewBox="0 0 24 24"><path d="M20 12a8 8 0 1 1-2.3-5.7M20 4v4.5h-4.5"/></svg>' });
  return el("div", { class: "vh" + (s.parent ? " sub-page" : "") }, el("div", {}, s.corp ? el("a", { class: "back", href: "#/settings" }, "← Настройки") : null,
    el("h1", {}, s.title), s.corp ? el("div", { class: "sub" }, s.sub) : null), el("div", { class: "acts" }, ...(acts || []), line, reload));
}

async function module(id) {
  if (!MODULES[id]) MODULES[id] = await import(`./sections/${id}.js`);
  return MODULES[id];
}

async function render(force = false) {
  const id = (location.hash.match(/^#\/([a-z]+)/) || [])[1] || "market";
  const s = BY_ID[id] || BY_ID.market;
  const cur = s.corp ? "settings" : s.parent || s.id;
  document.querySelectorAll(".nav a").forEach((a) => {
    if (a.dataset.id === cur) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  document.title = `CryptoPilot AI — ${s.title}`;
  const view = $("#view");
  const gen = ++ctx.gen;
  const y = window.scrollY;
  if (ctx.cleanup) { try { ctx.cleanup(); } catch { /* раздел уже закрыт */ } ctx.cleanup = null; }
  const body = el("div", {});
  const head = header(s);
  // Переход в раздел — сразу пустой раздел со строкой «загрузка…»; автообновление строит раздел отдельно и подменяет
  // готовым (без мигания и без потери прокрутки).
  if (!force || !view.firstChild) view.replaceChildren(head, body);
  try {
    const m = await module(s.id);
    if (gen !== ctx.gen) return;
    const res = await m.render(body, { force, section: s, me: ctx.me, header: $(".acts", head), sections: SECTIONS, toggleTheme, logout,
      version: (ctx.cfg && ctx.cfg.version) || "" });
    if (gen !== ctx.gen) { if (typeof res === "function") res(); return; }
    if (force && !body.isConnected) view.replaceChildren(head, body);
    if (typeof res === "function") ctx.cleanup = res;
    $(".status-line", head).textContent = "обновлено " + new Date().toLocaleTimeString("ru-RU");
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return start();
    if (gen !== ctx.gen) return;
    const st = $(".status-line", head); st.textContent = "ошибка: " + e.message; st.classList.add("bad");
    body.replaceChildren(el("div", { class: "card" }, el("div", { class: "m-na" }, "Раздел не загрузился: " + e.message)));
    if (!body.isConnected) view.replaceChildren(head, body);
  }
  if (!force) { view.focus({ preventScroll: true }); window.scrollTo(0, 0); } else window.scrollTo(0, y);
}

function schedule() {
  clearInterval(ctx.timer);
  // спокойное автообновление; страница сделки обновляется сама (live), не перестраивая график
  const live = () => (BY_ID[(location.hash.match(/^#\/([a-z]+)/) || [])[1]] || {}).live;
  ctx.timer = setInterval(() => { if (document.visibilityState === "visible" && !live()) render(true); }, 60000);
}

async function start() {
  try { ctx.cfg = (await api("/api/config")); } catch { ctx.cfg = { bot_username: "", version: "" }; }
  let me = null;
  try { me = await api("/api/me"); } catch { me = { authenticated: false }; }
  ctx.me = me;
  if (!me.authenticated) return gate("login");
  if (me.role !== "owner") return gate("forbidden");
  frame();
  window.onhashchange = () => render(false);
  window.addEventListener("cp:refresh", () => render(true));
  if (!location.hash || !/^#\/[a-z]+/.test(location.hash)) history.replaceState(null, "", "#/market");
  await render(false);
  schedule();
}

start();
