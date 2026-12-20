// Общее для графиков платформы: загрузка библиотеки, цвета темы, масштаб, фигуры поверх свечей (зоны, линии, подписи).
import { num } from "./core.js";

let LWC = null;
export async function lib() {
  if (LWC) return LWC;
  if (window.LightweightCharts) { LWC = window.LightweightCharts; return LWC; }
  LWC = await new Promise((res) => {
    const s = document.createElement("script");
    s.src = "/owner/vendor/lightweight-charts.js";
    s.onload = () => res(window.LightweightCharts || null); s.onerror = () => res(null);
    document.head.append(s);
  });
  return LWC;
}

export const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
export const colors = () => ({ ok: css("--ok"), bad: css("--bad"), ac: css("--ac"), warn: css("--warn"), tx: css("--tx"), tx2: css("--tx2"),
  tx3: css("--tx3"), line: css("--line"), bg: css("--bg"), s1: css("--s1"), s2: css("--s2"), font: css("--font") });
export const px = (x) => (x == null ? "—" : num(x, Math.abs(x) >= 100 ? 2 : Math.abs(x) >= 1 ? 4 : 6));

// Масштаб задаём, когда у контейнера есть ширина: график, созданный на нулевой ширине (скрытая вкладка,
// смена площадки), иначе сжимает свечи к правому краю.
export function whenSized(box, fn) {
  const run = () => { try { fn(); } catch { /* график уже удалён */ } };
  if (box.clientWidth > 0) return requestAnimationFrame(run);
  const ro = new ResizeObserver(() => { if (box.clientWidth > 0) { ro.disconnect(); requestAnimationFrame(run); } });
  ro.observe(box);
  return undefined;
}

/** Фигуры поверх свечей. shapes: boxes [{from,to,low,high,color,alpha,text}], lines [{points:[{time,price}],color,width,dash}],
 *  labels [{time,price,text,color,above,dot}]. Время — секунды открытия свечи, есть в данных серии. */
export class Shapes {
  constructor(shapes, col) { this.s = shapes; this.col = col; }
  attached(p) { this.series = p.series; this.chart = p.chart; }
  detached() { this.series = null; }
  updateAllViews() { /* координаты берутся при каждой отрисовке */ }
  paneViews() {
    const view = (z, fn) => ({ zOrder: () => z, renderer: () => ({ draw: (target) => {
      if (!this.series) return;
      target.useBitmapCoordinateSpace(({ context: c, bitmapSize: b, horizontalPixelRatio: hr, verticalPixelRatio: vr }) => {
        c.save(); fn(c, b, hr, vr); c.restore();
      });
    } }) });
    return [view("bottom", (c, b, hr, vr) => this.boxes(c, hr, vr)), view("top", (c, b, hr, vr) => { this.lines(c, hr, vr); this.labels(c, b, hr, vr); })];
  }
  x(t) { return this.chart.timeScale().timeToCoordinate(t); }
  y(p) { return this.series.priceToCoordinate(p); }
  boxes(c, hr, vr) {
    const half = this.chart.timeScale().options().barSpacing / 2;
    for (const z of this.s.boxes || []) {
      const x1 = this.x(z.from), x2 = this.x(z.to), y1 = this.y(z.high), y2 = this.y(z.low);
      if ([x1, x2, y1, y2].includes(null)) continue;
      const left = (x1 - half) * hr, w = (x2 - x1 + 2 * half) * hr, h = Math.max(2 * vr, (y2 - y1) * vr);
      c.fillStyle = z.color; c.globalAlpha = z.alpha; c.fillRect(left, y1 * vr, w, h);
      if (z.text) { c.globalAlpha = 1; c.fillStyle = this.col.tx2; c.font = `${11 * vr}px ${this.col.font}`; c.fillText(z.text, left + 4 * hr, y1 * vr - 5 * vr); }
    }
  }
  lines(c, hr, vr) {
    for (const l of this.s.lines || []) {
      const p = l.points.map((q) => [this.x(q.time), this.y(q.price)]);
      if (p.some(([x, y]) => x == null || y == null)) continue;
      c.strokeStyle = l.color; c.lineWidth = (l.width || 2) * hr; c.lineJoin = "round"; c.globalAlpha = 1;
      c.setLineDash((l.dash || []).map((d) => d * hr));
      c.beginPath(); p.forEach(([x, y], i) => (i ? c.lineTo(x * hr, y * vr) : c.moveTo(x * hr, y * vr))); c.stroke();
    }
    c.setLineDash([]);
  }
  labels(c, b, hr, vr) {
    c.font = `600 ${12 * vr}px ${this.col.font}`;
    const used = [];
    for (const l of this.s.labels || []) {
      const x0 = this.x(l.time), y0 = this.y(l.price);
      if (x0 == null || y0 == null) continue;
      const x = x0 * hr, y = y0 * vr, w = c.measureText(l.text).width + 12 * hr, h = 20 * vr;
      if (l.dot) { c.fillStyle = l.color; c.beginPath(); c.arc(x, y, 5 * hr, 0, 2 * Math.PI); c.fill(); c.strokeStyle = this.col.s1; c.lineWidth = 2 * hr; c.stroke(); }
      const left = Math.max(2 * hr, Math.min(x - w / 2, b.width - w - 2 * hr));
      let top = l.above ? y - h - 10 * vr : y + 10 * vr;
      // подписи не накрывают друг друга: следующая отодвигается дальше от свечи
      for (let k = 0; k < 6 && used.some((u) => left < u[0] + u[2] && left + w > u[0] && top < u[1] + h && top + h > u[1]); k += 1) top += (l.above ? -1 : 1) * (h + 3 * vr);
      top = Math.max(2 * vr, Math.min(top, b.height - h - 2 * vr));
      used.push([left, top, w]);
      c.fillStyle = this.col.s2; c.strokeStyle = l.color; c.lineWidth = hr;
      c.beginPath(); c.roundRect(left, top, w, h, 5 * hr); c.fill(); c.stroke();
      c.fillStyle = l.color; c.textBaseline = "middle"; c.fillText(l.text, left + 6 * hr, top + h / 2); c.textBaseline = "alphabetic";
    }
  }
}

/** Настройки графика: цвета темы, без сетки по вертикали, время — местное. */
export function options(LC, col, tf) {
  const two = (n) => String(n).padStart(2, "0");
  const day = (d) => `${two(d.getDate())}.${two(d.getMonth() + 1)}`, hm = (d) => `${two(d.getHours())}:${two(d.getMinutes())}`;
  return { autoSize: true,
    layout: { background: { type: "solid", color: col.s1 }, textColor: col.tx2, attributionLogo: true, fontFamily: col.font, fontSize: 12, panes: { separatorColor: col.line } },
    grid: { vertLines: { visible: false }, horzLines: { color: col.line } }, crosshair: { mode: LC.CrosshairMode.Normal },
    rightPriceScale: { borderVisible: false }, timeScale: { borderVisible: false, timeVisible: tf !== "1d", secondsVisible: false,
      tickMarkFormatter: (t, type) => { const d = new Date(t * 1000); return type >= 3 ? hm(d) : day(d); } },
    localization: { locale: "ru-RU", timeFormatter: (t) => { const d = new Date(t * 1000); return tf === "1d" ? day(d) : `${day(d)} ${hm(d)}`; } } };
}
