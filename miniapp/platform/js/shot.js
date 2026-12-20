// Анализ скриншота: картинка графика → та же картинка с уровнями, трендом и фигурами и текстовый разбор.
// Картинка уходит только на наш сервер и там не сохраняется; результат живёт до перезагрузки страницы.
import { el, api } from "./core.js";

const TFS = ["15m", "1h", "4h", "1d"], COINS = ["BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD"];
const S = { busy: false, error: null, res: null, file: null, symbol: "", tf: "" };   // переживает автообновление раздела
let HOST = null;

async function send(file) {
  if (!file || S.busy) return;
  if (!/^image\/(png|jpeg|webp)$/.test(file.type)) { S.error = "Нужна картинка PNG, JPEG или WebP."; draw(); return; }
  Object.assign(S, { busy: true, error: null, file });
  draw();
  const q = S.symbol && S.tf ? `?symbol=${encodeURIComponent(S.symbol)}&tf=${S.tf}` : "";
  try {
    S.res = await api("/api/owner/terminal/shot" + q, { method: "POST", headers: { "X-CP-Request": "1", "Content-Type": file.type }, body: file });
  } catch (e) { S.error = e.message; S.res = null; }
  S.busy = false;
  draw();
}

function pick(list, key, none) {
  const s = el("select", { "aria-label": none }, el("option", { value: "" }, none),
    ...list.map((v) => el("option", { value: v }, v.includes("/") ? v.split("/")[0] : v.toUpperCase())));
  s.value = S[key];
  s.onchange = () => { S[key] = s.value; if (S.file && Boolean(S.symbol) === Boolean(S.tf)) send(S.file); };
  return s;
}

function result(r) {
  return el("div", { class: "shot-res" },
    el("div", {}, el("img", { src: r.image, alt: "График с разметкой: уровни, тренд и фигуры" }),
      el("a", { class: "back", href: r.image, download: "analysis." + (r.image.startsWith("data:image/png") ? "png" : "jpg") }, "Сохранить картинку")),
    el("div", {}, el("ul", { class: "steps" }, ...r.blocks.map((b) => el("li", {}, el("b", {}, b.title), ...b.lines.map((t) => el("div", { class: "muted" }, t))))),
      el("small", { class: "muted" }, `Прочитано свечей: ${r.candles}. ${r.about} ${r.note}`)));
}

function draw() {
  if (!HOST) return;
  const input = el("input", { type: "file", accept: "image/png,image/jpeg,image/webp", hidden: "" });
  input.onchange = () => send(input.files[0]);
  const zone = el("label", { class: "shot-zone" + (S.busy ? " busy" : "") }, input,
    el("b", {}, S.busy ? "Разбираю график…" : S.res ? "Загрузить другой скриншот" : "Загрузить скриншот графика"),
    el("small", { class: "muted" }, "Свечной график, от 20 свечей. Укажите монету и таймфрейм — подставятся точные цены."));
  zone.ondragover = (e) => { e.preventDefault(); zone.classList.add("over"); };
  zone.ondragleave = () => zone.classList.remove("over");
  zone.ondrop = (e) => { e.preventDefault(); zone.classList.remove("over"); send(e.dataTransfer.files[0]); };
  HOST.replaceChildren(
    el("div", { class: "shot-bar" }, zone, pick(COINS, "symbol", "Монета"), pick(TFS, "tf", "Таймфрейм")),
    ...(S.error ? [el("div", { class: "alert" }, S.error)] : []), ...(S.res ? [result(S.res)] : []));
}

document.addEventListener("paste", (e) => {
  const f = HOST && HOST.isConnected && [...(e.clipboardData ? e.clipboardData.files : [])].find((x) => x.type.startsWith("image/"));
  if (f) { e.preventDefault(); send(f); }
});

export function shotBlock() {
  HOST = el("section", { class: "shot" });
  draw();
  return HOST;
}
