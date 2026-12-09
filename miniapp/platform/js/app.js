// CryptoPilot AI — единая платформа владельца. Вход — та же серверная сессия (Telegram Login Widget или Mini App);
// после входа владельца открывается Executive Command Center. 3D Headquarters и Professional Terminal — клиент
// команды CryptoPilot 3D (/3d/), та же сессия. Старый интерфейс Telegram Mini App — совместимый режим /tg.
import { $, el, icon, api, post, toast, HQ_URL, ApiError } from "./core.js";
import * as PK from "./passkey.js";

export const SECTIONS = [
  { id: "command", title: "Executive Command Center", short: "Command Center", icon: "grid", grp: "Корпорация",
    sub: "Состояние корпорации, капитал виртуальных контуров, исследования, сотрудники и то, что требует решения владельца." },
  { id: "hq", title: "3D Headquarters", short: "3D HQ", icon: "building", grp: "Корпорация",
    sub: "Виртуальная штаб-квартира команды CryptoPilot 3D: этажи, сотрудники и их работа по реальным событиям сервера." },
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
const BY_ID = Object.fromEntries(SECTIONS.map((s) => [s.id, s]));
const MODULES = {};
const ctx = { me: null, cfg: null, timer: 0, cleanup: null, gen: 0 };

// ------------------------------------------------------------------ вход
function signedIn(d) {
  try { if (d.token) sessionStorage.setItem("cp_token", d.token); } catch { /* без хранилища — cookie */ }
  history.replaceState(null, "", "#/command");
  start();
}

window.onTGAuth = async (user) => {                                    // Telegram Login Widget (data-onauth)
  if (!(user && user.id)) return;
  try {
    signedIn(await post("/api/auth/telegram", user));                  // подпись виджета проверяет сервер
  } catch (e) { toast("Вход не выполнен: " + e.message, "bad"); }
};

async function withBtn(btn, fn) {
  btn.disabled = true;
  try { await fn(); } catch (e) { toast(e.message, "bad"); } finally { btn.disabled = false; }
}

function passkeyLogin() {
  const box = el("div", { class: "login-alt" });
  if (!(ctx.methods && ctx.methods.passkey)) return box;
  if (!PK.supported()) {
    box.append(el("div", { class: "note" }, "Этот браузер не поддерживает passkeys — используйте вход через Telegram или код восстановления."));
  } else {
    const b = el("button", { class: "primary", html: icon("shield", "sm") + "Войти по passkey" });
    b.onclick = () => withBtn(b, async () => signedIn(await PK.login()));
    box.append(b);
  }
  const code = el("input", { type: "text", placeholder: "XXXXX-XXXXX-XXXXX-XXXXX", autocomplete: "one-time-code", "aria-label": "Код восстановления", spellcheck: "false" });
  const go = el("button", {}, "Войти по коду");
  go.onclick = () => withBtn(go, async () => {
    const d = await PK.recover(code.value.trim());
    toast(`Вход по коду восстановления. Осталось кодов: ${d.recovery_left}. Добавьте новый passkey в Control Center.`, "warn");
    signedIn(d);
  });
  box.append(el("details", { class: "recover" }, el("summary", {}, "Нет доступа к passkey? Вход по коду восстановления"),
    el("div", { class: "btnrow" }, code, go)));
  return box;
}

export function showCodes(codes, next) {
  const root = $("#root"); root.className = "boot";
  const text = codes.join("\n");
  const list = el("pre", { class: "codes" }, text);
  const copy = el("button", {}, "Скопировать");
  copy.onclick = async () => { try { await navigator.clipboard.writeText(text); toast("Скопировано", "ok"); } catch { toast("Скопируйте вручную", "warn"); } };
  const ok = el("button", { class: "primary" }, "Я сохранил коды");
  ok.onclick = next;
  root.replaceChildren(el("div", { class: "gate card" },
    el("h1", {}, "Коды восстановления"),
    el("p", {}, "Сохраните их вне этого устройства (например, распечатайте или в менеджере паролей). Каждый код срабатывает один раз и позволяет войти, если устройство с passkey потеряно. Больше они не будут показаны."),
    list, el("div", { class: "btnrow" }, copy, ok)));
}

function enrollGate(token) {
  const root = $("#root"); root.className = "boot"; root.removeAttribute("aria-busy");
  const b = el("button", { class: "primary", html: icon("shield", "sm") + "Создать passkey на этом устройстве" });
  b.onclick = () => withBtn(b, async () => {
    const d = await PK.register(PK.deviceLabel(), token);
    history.replaceState(null, "", "#/command");                       // одноразовая ссылка больше не нужна
    if (d.recovery_codes) showCodes(d.recovery_codes, () => signedIn(d)); else signedIn(d);
  });
  root.replaceChildren(el("div", { class: "gate card" },
    el("div", { class: "brand" }, el("span", { class: "mark" }, "CP"), el("div", {}, el("b", {}, "CryptoPilot AI"), el("small", {}, "Доступ владельца"))),
    el("h1", {}, "Добавить passkey владельца"),
    el("p", {}, "Ссылка выдана на сервере и действует 15 минут, один раз. Устройство попросит Windows Hello, отпечаток, лицо или PIN — passkey хранится на устройстве, платформа получает только открытый ключ."),
    PK.supported() ? b : el("div", { class: "note warn" }, "Этот браузер не поддерживает passkeys. Откройте ссылку в актуальном Chrome, Edge, Safari или Firefox.")));
}

function gate(kind) {
  const root = $("#root");
  root.className = "boot"; root.removeAttribute("aria-busy");
  const facts = el("div", { class: "facts" },
    el("span", { html: icon("shield", "sm") + " Вход по passkey или через Telegram, серверная сессия; ключи и пароли платформа не запрашивает" }),
    el("span", { html: icon("info", "sm") + " Реальных денег, торговых ключей и Live Trading нет; демо-контуры — только по решению владельца" }));
  const box = el("div", { class: "gate card" },
    el("div", { class: "brand" }, el("span", { class: "mark" }, "CP"), el("div", {}, el("b", {}, "CryptoPilot AI"), el("small", {}, "Investment Corporation"))));
  if (kind === "login") {
    box.append(el("h1", {}, "Executive Command Center"),
      el("p", {}, "Единая платформа корпорации: командный центр, 3D Headquarters, торговый терминал, глобальные рынки, торговый отдел, лаборатория стратегий, финансы, риск и управление."));
    box.append(passkeyLogin());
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
function frame() {
  const me = ctx.me, ver = (ctx.cfg && ctx.cfg.version) || "";
  const themeBtn = el("button", { class: "ghost icon", title: "Тема", "aria-label": "Сменить тему", onclick: () => {
    const t = document.documentElement.dataset.theme === "light" ? "dark" : "light";
    document.documentElement.dataset.theme = t; try { localStorage.setItem("cp.theme", t); } catch { /* нет хранилища */ }
    themeBtn.innerHTML = icon(t === "dark" ? "sun" : "moon"); } , html: icon(document.documentElement.dataset.theme === "light" ? "moon" : "sun") });
  const top = el("header", { class: "top" },
    el("a", { class: "brand", href: "#/command", "aria-label": "CryptoPilot AI" }, el("span", { class: "mark" }, "CP"),
      el("div", {}, el("b", {}, "CryptoPilot AI"), el("small", {}, "Investment Corporation · владелец"))),
    el("span", { class: "grow" }),
    el("span", { class: "portal-links" },
      el("a", { class: "btn", href: HQ_URL("lite"), title: "3D Headquarters (та же сессия)", html: icon("cube") + '<span class="lbl">3D HQ</span>' }),
      el("a", { class: "btn", href: HQ_URL("terminal"), title: "Professional Terminal 3D-команды (та же сессия)", html: icon("pulse") + '<span class="lbl">Pro Terminal</span>' })),
    el("span", { class: "env" }, el("span", { class: "chip info", title: "Реальных денег и Live Trading нет" }, "PAPER · DEMO"),
      ver ? el("span", { class: "chip ver", title: "версия сервера" }, ver) : null),
    themeBtn,
    el("span", { class: "who" }, el("span", { class: "chip ok" }, "владелец"),
      el("button", { class: "ghost sm", onclick: logout, title: "Выйти" }, "Выйти")));
  const side = el("nav", { class: "side", "aria-label": "Разделы платформы" });
  let grp = "";
  for (const s of SECTIONS) {
    if (s.grp !== grp) { grp = s.grp; side.append(el("div", { class: "grp" }, grp)); }
    side.append(el("a", { href: "#/" + s.id, "data-id": s.id, html: icon(s.icon) + `<span class="lt">${s.title}</span><span class="st">${s.short}</span>` }));
  }
  side.append(el("div", { class: "foot" },
    el("a", { href: "/tg", title: "Старый интерфейс Telegram Mini App (совместимый режим)" }, "Telegram Mini App (совместимый режим)"),
    el("a", { href: "/owner/command" }, "Классические панели владельца")));
  const main = el("main", { class: "view", id: "view", tabindex: "-1" });
  const app = el("div", { class: "app" }, top, side, main);
  const root = $("#root"); root.className = ""; root.removeAttribute("aria-busy");
  root.replaceChildren(app);
}

function header(s, acts) {
  const line = el("span", { class: "status-line" }, "загрузка…");
  const reload = el("button", { class: "sm", onclick: () => render(true), html: icon("pulse", "sm") + "Обновить" });
  return el("div", { class: "vh" }, el("div", {}, el("h1", {}, s.title), el("div", { class: "sub" }, s.sub)),
    el("div", { class: "acts" }, ...(acts || []), line, reload));
}

async function module(id) {
  if (!MODULES[id]) MODULES[id] = await import(`./sections/${id}.js`);
  return MODULES[id];
}

async function render(force = false) {
  const id = (location.hash.match(/^#\/([a-z]+)/) || [])[1] || "command";
  const s = BY_ID[id] || BY_ID.command;
  document.querySelectorAll(".side a").forEach((a) => {
    if (a.dataset.id === s.id) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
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
    const res = await m.render(body, { force, section: s, me: ctx.me, header: $(".acts", head) });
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
  ctx.timer = setInterval(() => { if (document.visibilityState === "visible") render(true); }, 60000);   // спокойное автообновление
}

async function start() {
  try { ctx.cfg = (await api("/api/config")); } catch { ctx.cfg = { bot_username: "", version: "" }; }
  let me = null;
  try { me = await api("/api/me"); } catch { me = { authenticated: false }; }
  ctx.me = me;
  const enroll = location.hash.match(/^#\/enroll\?t=([A-Za-z0-9_-]+)/);
  if (enroll) { ctx.methods = await PK.methods(); return enrollGate(enroll[1]); }
  if (!me.authenticated) { ctx.methods = await PK.methods(); return gate("login"); }
  if (me.role !== "owner") return gate("forbidden");
  frame();
  window.onhashchange = () => render(false);
  window.addEventListener("cp:refresh", () => render(true));
  if (!location.hash || !/^#\/[a-z]+/.test(location.hash)) history.replaceState(null, "", "#/command");
  await render(false);
  schedule();
}

start();
