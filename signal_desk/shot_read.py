"""Чтение свечей с картинки графика: без внешних сервисов и языковых моделей, только Pillow и numpy.

Свечи — это одинаковые по ширине столбики двух цветов, стоящие с постоянным шагом. Порядок работы:
фон → два цвета столбиков → шаг и ширина → у каждой свечи верх и низ тела и теней в пикселях.
Какой цвет означает рост, решает сама картинка: у свечей открытие почти совпадает с прошлым закрытием, поэтому
подходит и зелёный/красный, и любая другая пара. Если проверка не сходится, свечи не выдумываются — ShotError.

Значения — высота в пикселях от нижнего края картинки (цена растёт вверх); в цены их переводит `signal_desk.shot`.
"""
from __future__ import annotations

import io
import itertools
import warnings
from dataclasses import dataclass, field

import numpy as np
from PIL import Image, ImageOps

MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 10_000_000          # экран 4K — 8,3 млн
ROWS = 256                     # строк за один шаг: расчёт расстояний между цветами не держит в памяти всю картинку
MIN_W, MIN_H = 320, 200
FORMATS = ("PNG", "JPEG", "WEBP")
BG_DIST = 45                   # ближе к фону — сетка, подписи и полупрозрачный объём
COLOR_TOL = 62                 # пиксели одного цвета после сжатия JPEG
MAX_COLORS = 6
MIN_CANDLES = 20
MIN_WIDTH = 3                  # тело уже 3 пикселей не отличить от тени
MAX_JUMP = 0.35                # открытие против прошлого закрытия, доля обычного размаха свечи
TRIM = 8                       # столько крайних мест может занять подпись оси
MIN_FILLED = 0.85              # прочитанных свечей среди мест на шаге


class ShotError(ValueError):
    """Картинку нельзя прочитать; текст показывается владельцу."""


NOT_READ = ("Не удалось прочитать свечи. Нужен скриншот свечного графика: видно от 20 свечей, они не закрыты рисунками, "
            "между ними есть просвет. Линейные графики не подходят.")


@dataclass
class Candles:
    k: np.ndarray                       # номер места свечи на шаге
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray                       # noqa: E741 — обычные имена цен свечи
    c: np.ndarray
    x0: float                           # середина нулевой свечи, пиксели
    step: float
    width: float
    size: tuple                         # (ширина, высота) картинки
    dark: bool
    jump: float = field(default=0.0)    # насколько открытия расходятся с прошлыми закрытиями

    def x(self, k) -> float:
        return self.x0 + self.step * float(k)


def decode(data: bytes) -> Image.Image:
    if not data:
        raise ShotError("Файл пустой.")
    if len(data) > MAX_BYTES:
        raise ShotError(f"Файл больше {MAX_BYTES // 1024 // 1024} МБ.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data), formats=FORMATS)
            w, h = img.size
            if w * h > MAX_PIXELS:
                raise ShotError("Картинка слишком большая: до 10 мегапикселей.")
            if w < MIN_W or h < MIN_H:
                raise ShotError(f"Картинка слишком маленькая: нужно от {MIN_W}×{MIN_H} пикселей.")
            return ImageOps.exif_transpose(img).convert("RGB")
    except ShotError:
        raise
    except Exception as exc:                             # noqa: BLE001 — Pillow бросает разные ошибки на битых файлах
        raise ShotError("Файл не открывается как картинка PNG, JPEG или WebP.") from exc


def _dist(a: np.ndarray, color) -> np.ndarray:
    d = a.astype(np.float32) - np.asarray(color, dtype=np.float32)
    return np.sqrt((d * d).sum(axis=-1))


def _by_rows(a: np.ndarray, fn) -> np.ndarray:
    """Маска картинки, посчитанная полосами строк."""
    out = np.empty(a.shape[:2], dtype=bool)
    for y in range(0, len(a), ROWS):
        out[y:y + ROWS] = fn(a[y:y + ROWS])
    return out


def _codes(a: np.ndarray, bits: int) -> np.ndarray:
    q = (a >> (8 - bits)).astype(np.uint16)
    return (q[..., 0] << (2 * bits)) | (q[..., 1] << bits) | q[..., 2]


def background(a: np.ndarray) -> np.ndarray:
    code = _codes(a, 5)
    top = sum(np.bincount(code[y:y + ROWS].ravel(), minlength=1 << 15) for y in range(0, len(a), ROWS)).argmax()
    return a[code == top][:200_000].mean(axis=0)


def _tall(m: np.ndarray) -> np.ndarray:
    """Только высокие вертикальные отрезки: горизонтальные линии, их точки и мелкий текст пропадают.

    Порог — 3 пикселя, а на экранах высокой плотности больше: там и линии толще."""
    n = max(3, round(m.shape[0] / 450))
    core = m[:len(m) - n + 1].copy()                     # начало отрезка длиной n
    for s in range(1, n):
        core &= m[s:len(m) - n + 1 + s]
    out = np.zeros_like(m)
    for s in range(n):
        out[s:s + len(core)] |= core
    return out


def colors(a: np.ndarray, bg: np.ndarray) -> list[np.ndarray]:
    """Частые цвета столбиков: считаются только пиксели, у которых соседи сверху и снизу того же цвета."""
    code = _codes(a, 4)
    same = np.zeros(code.shape, dtype=bool)
    same[1:-1] = (code[1:-1] == code[:-2]) & (code[1:-1] == code[2:])
    same &= _by_rows(a, lambda p: _dist(p, bg) > BG_DIST)
    px, cd = a[same], code[same]
    if not len(px):
        return []
    cnt = np.bincount(cd, minlength=4096)
    found: list[list] = []
    for c in np.argsort(cnt)[::-1][:60]:
        if cnt[c] < 40:
            break
        mean = px[cd == c].mean(axis=0)
        near = next((f for f in found if np.linalg.norm(f[0] - mean) < COLOR_TOL * 0.8), None)
        if near is None:
            found.append([mean, int(cnt[c])])
        else:                                            # центр цвета не сдвигается: он взят по самому частому оттенку
            near[1] += int(cnt[c])
    found.sort(key=lambda f: -f[1])
    return [f[0] for f in found[:MAX_COLORS]]


def _blobs(m: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Связные пятна маски: (x0, x1, y0, y1) включительно."""
    t = np.zeros((m.shape[1], m.shape[0] + 2), dtype=np.int8)
    t[:, 1:-1] = m.T
    d = np.diff(t, axis=1)
    st, en = np.argwhere(d == 1), np.argwhere(d == -1)
    n = len(st)
    if not n or n > 120_000:
        return []
    col, y0, y1 = st[:, 0].tolist(), st[:, 1].tolist(), (en[:, 1] - 1).tolist()
    parent = list(range(n))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first = np.searchsorted(st[:, 0], np.arange(m.shape[1] + 1)).tolist()
    for x in range(1, m.shape[1]):
        i, j = first[x - 1], first[x]
        while i < first[x] and j < first[x + 1]:
            if y1[i] < y0[j]:
                i += 1
            elif y1[j] < y0[i]:
                j += 1
            else:
                parent[root(j)] = root(i)
                if y1[i] < y1[j]:
                    i += 1
                else:
                    j += 1
    box: dict[int, list] = {}
    for i in range(n):
        b = box.setdefault(root(i), [col[i], col[i], y0[i], y1[i]])
        b[0], b[1] = min(b[0], col[i]), max(b[1], col[i])
        b[2], b[3] = min(b[2], y0[i]), max(b[3], y1[i])
    return [tuple(b) for b in box.values()]


def _lattice(xs: np.ndarray) -> tuple[float, float] | None:
    """Шаг и середина первой свечи: x = x0 + step·k."""
    xs = np.unique(np.round(xs, 1))
    d = np.diff(xs)
    d = d[d >= 2.5]
    if len(d) < MIN_CANDLES // 2:
        return None
    step = float(np.median(d))
    for _ in range(6):
        k = np.concatenate([[0], np.cumsum(np.round(np.diff(xs) / step))])
        if k[-1] < MIN_CANDLES - 1:
            return None
        new, x0 = np.polyfit(k, xs, 1)
        if abs(new - step) < 1e-4:
            break
        step = float(new)
    off = np.abs(xs - (x0 + step * k))
    if np.median(off) > max(0.9, 0.12 * step):
        return None
    return float(step), float(x0)


def _drop_lines(m: np.ndarray, tall: np.ndarray, step: float) -> np.ndarray:
    """Убирает тонкие горизонтальные линии цвета свечи (линия цены), сохраняя плоские тела."""
    n = int(round(1.6 * step))
    thin = m & ~tall
    if n < 4 or not thin.any():
        return m
    run = np.zeros((m.shape[0], m.shape[1] + 1), dtype=np.int16)
    np.cumsum(thin, axis=1, dtype=np.int16, out=run[:, 1:])
    full = (run[:, n:] - run[:, :-n]) == n               # начало отрезка длиной n без просветов
    cut = np.zeros_like(m)
    for s in range(n):
        cut[:, s:s + full.shape[1]] |= full
    return m & ~(cut & thin)


def _groups(rows: np.ndarray, gap: int) -> list[tuple[int, int]]:
    if not len(rows):
        return []
    br = np.where(np.diff(rows) > gap)[0]
    lo = np.concatenate([[0], br + 1])
    hi = np.concatenate([br, [len(rows) - 1]])
    return [(int(rows[a]), int(rows[b])) for a, b in zip(lo, hi)]


def _read(ma: np.ndarray, mb: np.ndarray, step: float, x0: float, width: int, y_from: int, y_to: int):
    """Свечи на шаге внутри полосы строк: список (k, верх тени, верх тела, низ тела, низ тени, цвет)."""
    big_h, big_w = ma.shape
    gap = max(5, round(0.008 * big_h))
    need = max(2, int(np.ceil(0.6 * width)))
    slots = []
    for k in range(int(np.floor(-x0 / step)), int(np.ceil((big_w - x0) / step)) + 1):
        mid = x0 + step * k
        a, b = int(round(mid - (width - 1) / 2)), int(round(mid + (width - 1) / 2))
        if a < 0 or b >= big_w:
            continue
        sa, sb = ma[y_from:y_to, a:b + 1], mb[y_from:y_to, a:b + 1]
        cnt = (sa | sb).sum(axis=1)
        gr = _groups(np.where(cnt > 0)[0], gap)
        gr = [(p, q) for p, q in gr if (cnt[p:q + 1] >= need).any()]
        if gr:
            slots.append((k, sa, sb, cnt, gr))
    if len(slots) < MIN_CANDLES:
        return []
    # столбики объёма и гистограммы стоят на общей линии: такие отрезки — не свечи
    ends = np.array([g[-1][1] for *_, g in slots])
    base = int(np.bincount(ends).argmax())
    if (np.abs(ends - base) <= 1).mean() > 0.5:
        slots = [(k, sa, sb, cnt, [g for g in gr if abs(g[1] - base) > 1]) for k, sa, sb, cnt, gr in slots]
    out = []
    for k, sa, sb, cnt, gr in slots:
        if not gr:
            continue
        p, q = max(gr, key=lambda g: int(cnt[g[0]:g[1] + 1].sum()))
        body = np.where(cnt[p:q + 1] >= need)[0] + p
        if step - width >= 2 and body[-1] - body[0] >= 3:
            # просвет рядом закрашен — это плашка цены или рисунок, а не свеча
            sides = [int(round(x0 + step * (k + d))) for d in (-0.5, 0.5)]
            near = [(ma | mb)[body[0] + y_from:body[-1] + y_from + 1, s].mean() for s in sides if 0 <= s < big_w]
            if near and (max(near) if body[-1] - body[0] >= 7 else min(near)) > 0.5:
                continue
        na, nb = int(sa[p:q + 1].sum()), int(sb[p:q + 1].sum())
        out.append((k, p + y_from, int(body[0]) + y_from, int(body[-1]) + y_from, q + y_from, 0 if na >= nb else 1))
    return out


def _longest(rows: list) -> list:
    """Самый длинный участок без больших пропусков: отсекает значки и подписи в стороне."""
    best, cur = [], rows[:1]
    for prev, r in zip(rows, rows[1:]):
        if r[0] - prev[0] > 4:
            best = max(best, cur, key=len)
            cur = []
        cur.append(r)
    return max(best, cur, key=len)


def _trim(rows: list) -> list:
    """Убирает с краёв места, оторванные от соседней свечи больше чем на её размах: подписи оси и значки."""
    size = max(2.0, float(np.median([r[4] - r[1] for r in rows])))
    cut = [j for j in range(1, len(rows)) if max(rows[j][1] - rows[j - 1][4], rows[j - 1][1] - rows[j][4]) > size]
    start = max([j for j in cut if j <= TRIM], default=0)
    end = min([j for j in cut if j >= len(rows) - TRIM], default=len(rows))
    return rows[start:end]


def _bands(m: np.ndarray) -> list[tuple[int, int]]:
    """Панели картинки (цена, объём, индикаторы) — полосы строк, разделённые пустотой."""
    gr = _groups(np.where(m.any(axis=1))[0], max(6, round(0.015 * m.shape[0])))
    return [(a, b + 1) for a, b in gr if b - a >= 0.06 * m.shape[0]]


def read(img: Image.Image) -> Candles:
    a = np.asarray(img, dtype=np.uint8)
    big_h, big_w = a.shape[:2]
    bg = background(a)
    masks = []
    for col in colors(a, bg):
        m = _by_rows(a, lambda p, col=col: (lambda d: (d <= COLOR_TOL) & (d < _dist(p, bg)))(_dist(p, col)))
        if m.mean() > 0.4:
            continue
        tall = _tall(m)
        blobs = [b for b in _blobs(tall) if b[3] - b[2] >= 2 and b[1] - b[0] + 1 <= big_w / 12]
        masks.append((m, tall, blobs))
    best = None
    for (m1, t1, b1), (m2, t2, b2) in itertools.combinations(masks, 2):
        blobs = [b for b in b1 + b2 if b[1] - b[0] + 1 >= MIN_WIDTH]
        if len(blobs) < MIN_CANDLES // 2:
            continue
        for y0, y1 in _bands(t1 | t2):
            part = [b for b in blobs if b[2] >= y0 and b[3] < y1]
            if len(part) < MIN_CANDLES // 2:
                continue
            w = np.array([b[1] - b[0] + 1 for b in part])
            area = w * np.array([b[3] - b[2] + 1 for b in part])
            width = int(np.bincount(w, weights=area).argmax())   # по площади: мелких помех бывает больше, чем свечей
            ok = np.abs(w - width) <= max(1, round(0.15 * width))
            lat = _lattice(np.array([(b[0] + b[1]) / 2 for b, good in zip(part, ok) if good]))
            if not lat or lat[0] < width * 0.95:
                continue
            step, x0 = lat
            rows = _read(_drop_lines(m1, t1, step), _drop_lines(m2, t2, step), step, x0, width, y0, y1)
            if len(rows) < MIN_CANDLES:
                continue
            rows = _trim(_longest(rows))
            n = len(rows)
            if n < MIN_CANDLES or n / (rows[-1][0] - rows[0][0] + 1) < MIN_FILLED:
                continue
            r = np.array(rows, dtype=float)
            near = np.diff(r[:, 0]) == 1
            size = max(float(np.median(r[:, 4] - r[:, 1])), 2.0)
            for up in (0, 1):
                grow = r[:, 5] == up
                op, cl = np.where(grow, r[:, 3], r[:, 2]), np.where(grow, r[:, 2], r[:, 3])
                diff = np.sort(np.abs(op[1:] - cl[:-1])[near])
                jump = float(diff[:max(1, int(0.9 * len(diff)))].mean()) / size     # десятая часть — место для помех
                if jump > MAX_JUMP or not 0.05 < grow.mean() < 0.95:
                    continue
                score = n * (1 - jump)
                if best is None or score > best[0]:
                    best = (score, r, op, cl, step, x0, width, jump)
    if best is None:
        raise ShotError(NOT_READ)
    _, r, op, cl, step, x0, width, jump = best
    k0 = r[0, 0]
    flip = lambda y: big_h - y                                              # noqa: E731
    return Candles(k=(r[:, 0] - k0).astype(int), o=flip(op), h=flip(r[:, 1]), l=flip(r[:, 4]), c=flip(cl),
                   x0=x0 + step * k0, step=step, width=width, size=(big_w, big_h), dark=bool(bg.mean() < 128), jump=jump)
