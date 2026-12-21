"""Анализ скриншота: чтение свечей с картинки, фигуры, подстановка цен, отказ на непригодных картинках, HTTP."""
from __future__ import annotations

import io
import tracemalloc
import unittest
from itertools import pairwise
from unittest import mock

import numpy as np
import pandas as pd
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw

from signal_desk import figures, shot, shot_api, shot_read
from tests.test_futures_api import _errors

H4 = 4 * 3600_000
DARK = {"bg": (19, 23, 34), "up": (8, 153, 129), "down": (242, 54, 69), "grid": (42, 46, 57)}
LIGHT = {"bg": (255, 255, 255), "up": (41, 98, 255), "down": (20, 20, 20), "grid": (225, 227, 233)}


def walk(n: int = 70, seed: int = 3) -> list:
    """Случайные свечи [t, o, h, l, c, v]: открытие равно прошлому закрытию, как на крипторынке."""
    r = np.random.default_rng(seed)
    out, p = [], 50_000.0
    for k in range(n):
        c = p * (1 + r.normal(0, 0.008))
        out.append([k * H4, p, max(p, c) * (1 + abs(r.normal(0, 0.003))), min(p, c) * (1 - abs(r.normal(0, 0.003))), c, 1.0])
        p = c
    return out


def picture(rows: list, theme: dict, *, step: int = 14, body: int = 9, size=(1200, 640), extras: bool = True) -> Image.Image:
    """Картинка, похожая на обычный терминал: сетка, объём, средняя, линия и плашка последней цены."""
    img = Image.new("RGB", size, theme["bg"])
    d = ImageDraw.Draw(img)
    lo, hi = min(r[3] for r in rows), max(r[2] for r in rows)
    y = lambda p: round(40 + (hi - p) / (hi - lo) * (size[1] - 200))     # noqa: E731
    if extras:
        for g in range(60, size[1], 80):
            d.line([(0, g), (size[0], g)], fill=theme["grid"])
    for k, (_, o, h, lw, c, _v) in enumerate(rows):
        col, x = theme["up"] if c >= o else theme["down"], 20 + k * step
        if extras:
            faded = tuple((a + b) // 2 for a, b in zip(col, theme["bg"]))
            d.rectangle([x - body // 2, size[1] - 20 - (k * 37 % 60), x + body // 2, size[1] - 20], fill=faded)
        d.line([(x, y(h)), (x, y(lw))], fill=col)
        d.rectangle([x - body // 2, y(max(o, c)), x + body // 2, y(min(o, c))], fill=col)
    if extras:
        ma = pd.Series([r[4] for r in rows]).rolling(10, min_periods=1).mean()
        d.line([(20 + k * step, y(v)) for k, v in enumerate(ma)], fill=(240, 180, 40), width=2)
        last = y(rows[-1][4])
        col = theme["up"] if rows[-1][4] >= rows[-1][1] else theme["down"]
        for x in range(0, size[0], 4):
            d.point((x, last), fill=col)
        d.rectangle([size[0] - 80, last - 10, size[0], last + 10], fill=col)
    return img


def data(img: Image.Image, fmt: str = "PNG", **kw) -> bytes:
    b = io.BytesIO()
    img.save(b, fmt, **kw)
    return b.getvalue()


def path(tops: list, per: int = 8) -> pd.DataFrame:
    """Свечи по ломаной: `tops` — значения её вершин."""
    c = [float(tops[0])]
    for a, b in pairwise(tops):
        c += list(np.linspace(a, b, per + 1)[1:])
    c = np.array(c)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"t": np.arange(len(c)) * 1000, "o": o, "h": np.maximum(o, c) + .4, "l": np.minimum(o, c) - .4, "c": c, "v": 0.0})


class Reading(unittest.TestCase):
    def check(self, rows, raw, worst=0.25):
        c = shot_read.read(shot_read.decode(raw))
        self.assertGreaterEqual(len(c.k), 0.95 * len(rows))
        real = np.array([r[1:5] for r in rows])[c.k]
        mine = np.stack([c.o, c.h, c.l, c.c], axis=1)
        a, b = np.polyfit(mine.ravel(), real.ravel(), 1)
        self.assertGreater(a, 0)                                          # рост вверх: цвет роста определён верно
        err = np.abs(a * mine + b - real) / np.median(real[:, 1] - real[:, 2])
        self.assertLess(err.mean(), worst)

    def test_candles_are_read_in_any_colours_and_after_compression(self):
        rows = walk()
        for name, theme in (("dark", DARK), ("light", LIGHT)):
            for fmt, kw in (("PNG", {}), ("JPEG", {"quality": 70})):
                with self.subTest(theme=name, fmt=fmt):
                    self.check(rows, data(picture(rows, theme), fmt, **kw))

    def test_phone_screenshot_with_wide_candles(self):
        rows = walk(30)
        self.check(rows, data(picture(rows, DARK, step=36, body=25, size=(1170, 1600))))

    def test_price_label_is_not_a_candle(self):
        rows = walk()
        c = shot_read.read(shot_read.decode(data(picture(rows, DARK))))
        self.assertLessEqual(len(c.k), len(rows))

    def test_big_picture_does_not_eat_the_memory(self):
        """Регрессия: на staging картинка 8 Мп заняла больше 512 МБ, и процесс был остановлен."""
        img = picture(walk(), DARK).resize((3840, 2160), Image.Resampling.NEAREST)
        tracemalloc.start()
        try:
            c = shot_read.read(img)
            peak = tracemalloc.get_traced_memory()[1] / 2 ** 20
        finally:
            tracemalloc.stop()
        self.assertGreater(len(c.k), 60)
        self.assertLess(peak, 250)

    def test_full_4k_analysis_stays_under_250_mb(self):
        """Весь разбор 4K-картинки (чтение, анализ, разметка, PNG) — пик памяти numpy меньше 250 МБ."""
        raw = data(picture(walk(), DARK).resize((3840, 2160), Image.Resampling.BICUBIC))
        tracemalloc.start()
        try:
            r = shot.run(raw)
            peak = tracemalloc.get_traced_memory()[1] / 2 ** 20
        finally:
            tracemalloc.stop()
        self.assertGreater(r["candles"], 60)
        self.assertLess(peak, 250)

    def test_unreadable_pictures_are_refused_not_invented(self):
        noise = Image.fromarray(np.random.default_rng(1).integers(0, 255, (400, 600, 3), dtype=np.uint8))
        line = Image.new("RGB", (900, 500), (255, 255, 255))
        ImageDraw.Draw(line).line([(x, 250 + (x * 7 % 90)) for x in range(0, 900, 12)], fill=(8, 153, 129), width=3)
        bars = Image.new("RGB", (900, 500), (255, 255, 255))
        d = ImageDraw.Draw(bars)
        for k in range(60):                                               # столбчатая диаграмма: общая нижняя линия
            d.rectangle([10 + k * 14, 450 - (k * 53 % 300), 19 + k * 14, 450], fill=(8, 153, 129) if k % 3 else (242, 54, 69))
        for name, img in (("шум", noise), ("линия", line), ("столбцы", bars), ("мало свечей", picture(walk(12), DARK)),
                          ("пусто", Image.new("RGB", (600, 400), (10, 10, 10)))):
            with self.subTest(name), self.assertRaises(shot_read.ShotError):
                shot_read.read(shot_read.decode(data(img)))

    def test_bad_files_are_refused(self):
        big = data(Image.new("L", (5000, 4000)))
        for raw in (b"", b"<svg></svg>", b"\x89PNG\r\n\x1a\n" + b"0" * 50, data(Image.new("RGB", (50, 50))), big,
                    data(Image.new("RGB", (600, 400)), "BMP"), b"0" * (shot_read.MAX_BYTES + 1)):
            with self.subTest(raw[:12]), self.assertRaises(shot_read.ShotError):
                shot_read.decode(raw)


class Figures(unittest.TestCase):
    def names(self, tops):
        d = path(tops)
        return [(f["title"], f["status"]) for f in figures.find(d, float((d["h"] - d["l"]).mean()))]

    def test_textbook_shapes(self):
        for tops, want in (([80, 100, 90, 100, 93], ("Двойная вершина", "forming")),
                           ([80, 100, 90, 100, 86], ("Двойная вершина", "confirmed")),
                           ([120, 100, 110, 100, 107], ("Двойное дно", "forming")),
                           ([80, 95, 88, 104, 88, 95, 90], ("Голова и плечи", "forming")),
                           ([120, 105, 112, 96, 112, 105, 110], ("Перевёрнутая голова и плечи", "forming")),
                           ([80, 100, 84, 97, 87, 95, 89.5, 92], ("Симметричный треугольник", "inside")),
                           ([80, 90, 84, 94, 88, 98, 92, 102], ("Восходящий канал", "inside")),
                           ([90, 100, 90, 100, 90, 100, 94], ("Боковик", "inside"))):
            with self.subTest(want[0]):
                self.assertIn(want, self.names(tops))

    def test_straight_move_has_no_figure(self):
        self.assertEqual(self.names([60, 100]), [])

    def test_cancelled_double_top_is_not_shown(self):
        self.assertNotIn("Двойная вершина", [t for t, _ in self.names([80, 100, 90, 100, 108])])


class Analysis(unittest.TestCase):
    def setUp(self):
        self.rows = walk(400)
        self.raw = data(picture(self.rows[300:370], DARK))

    def test_prices_come_from_the_matched_real_candles(self):
        r = shot.run(self.raw, self.rows)
        self.assertTrue(r["matched"])
        self.assertEqual(r["end_ms"], self.rows[369][0])
        levels = next(b for b in r["blocks"] if b["title"] == "Уровни")["lines"]
        self.assertRegex(levels[0], r"^[RS]1 \d\d \d{3},\d\d — ")

    def test_screenshot_with_a_candle_the_venue_does_not_have_yet(self):
        self.assertTrue(shot.run(self.raw, self.rows[:369])["matched"])

    def test_other_market_gives_no_prices(self):
        r = shot.run(self.raw, walk(400, seed=77))
        self.assertFalse(r["matched"])
        self.assertNotRegex(" ".join(x for b in r["blocks"] for x in b["lines"]), r"\d \d{3}")

    def test_picture_keeps_its_size_and_gets_the_markup(self):
        r = shot.run(self.raw)
        src, out = Image.open(io.BytesIO(self.raw)).convert("RGB"), Image.open(io.BytesIO(r["image"])).convert("RGB")
        self.assertEqual(src.size, out.size)
        self.assertGreater((np.asarray(src) != np.asarray(out)).any(axis=2).sum(), 2000)

    def test_texts_do_not_advise(self):
        for seed in range(6):
            r = shot.run(data(picture(walk(80, seed), DARK)))
            text = " ".join([b["title"] for b in r["blocks"]] + [x for b in r["blocks"] for x in b["lines"]] + [r["note"]]).lower()
            for w in ("покупай", "продавай", "входи", "сигнал", "купить", "продать"):
                self.assertNotIn(w, text)
            self.assertEqual([b["title"].split(":")[0] for b in r["blocks"]][0], "Тренд")
            self.assertEqual([b["title"] for b in r["blocks"]][-2:], ["Сценарии", "Как бы я зашёл в сделку"])

    def test_trade_plan_has_numbers_when_matched(self):
        r = shot.run(self.raw, self.rows)
        lines = next(b for b in r["blocks"] if b["title"] == "Как бы я зашёл в сделку")["lines"]
        self.assertRegex(lines[0], r"^Основной сценарий: (LONG от S1|SHORT от R1) — ")
        get = {t.split(": ")[0]: t.split(": ", 1)[1] for t in lines if ": " in t}
        val = lambda t: float(t.split(" (")[0].replace(" ", "").replace(",", "."))      # noqa: E731
        e, stop, t1 = val(get["Точка входа"]), val(get["Стоп-лосс"]), val(get["Цель 1 (1:3)"])
        self.assertAlmostEqual(abs(t1 - e), 3 * abs(e - stop), delta=0.02 * abs(e - stop) + 0.02)
        self.assertRegex(get["Стоп-лосс"], r"\(−\d+,\d\d% от входа\)")
        self.assertIn("Почему именно так:", lines)
        self.assertTrue(any(t.startswith("• Тренд") for t in lines))

    def test_trade_plan_in_words_without_coin(self):
        lines = next(b for b in shot.run(self.raw)["blocks"] if b["title"] == "Как бы я зашёл в сделку")["lines"]
        self.assertIn("Цифры появятся, если выбрать монету и таймфрейм картинки", lines)


class EntryPlan(unittest.TestCase):
    TA = {"structure": {"dir": 0, "text": "вершины и впадины без порядка"}, "sweeps": [], "figures": [],
          "position": {"zone": "mid"}}
    S1 = {"low": 95.0, "high": 96.0, "touches": 3}
    R1 = {"low": 110.0, "high": 111.0, "touches": 2}
    R2 = {"low": 130.0, "high": 131.0, "touches": 2}

    def plan(self, trend=0, ta=None, above=None, below=None, last=100.0):
        return shot.entry_plan(trend, ta or self.TA, [self.R1, self.R2] if above is None else above,
                               [self.S1] if below is None else below, last, 2.0, 99.0, val=lambda v: v)

    def test_mid_range_waits_for_the_level_with_a_limit(self):
        lines = self.plan(trend=1)
        self.assertEqual(lines[0], "Основной сценарий: LONG от S1 — лимитная заявка на уровне, по рынку не догонять")
        self.assertIn("Точка входа: 96", lines)
        self.assertIn("Стоп-лосс: 94,4 (−1,67% от входа)", lines)              # 95 − 0,3 × ATR 2
        self.assertIn("Цель 1 (1:3): 100,80", lines)
        self.assertIn("Цель 2 (следующий уровень): R1 110,50", lines)
        self.assertIn("• Цена в середине диапазона S1–R1: заявка ждёт уровень, а не открывается посередине", lines)

    def test_level_closer_than_target_is_named(self):
        lines = self.plan(trend=-1, below=[{"low": 106.0, "high": 107.0, "touches": 2}], last=108.0)
        self.assertEqual(lines[0].split(" — ")[0], "Основной сценарий: SHORT от R1")
        self.assertIn("Цель 1 (1:3): 105,20", lines)
        self.assertIn("Цель 2 (следующий уровень): уровня за целью 1 на картинке нет", lines)
        self.assertIn("• Поддержка 106,50 ближе цели 1 — у этого уровня часть позиции разумно закрыть", lines)

    def test_without_trend_the_nearer_level_wins(self):
        self.assertIn("LONG от S1", self.plan(last=97.0)[0])
        self.assertIn("SHORT от R1", self.plan(last=109.0)[0])

    def test_no_support_turns_to_the_other_side_and_no_levels_means_wait(self):
        self.assertIn("SHORT от R1", self.plan(trend=1, below=[])[0])
        self.assertEqual(self.plan(trend=1, below=[], above=[]),
                         ["Ориентиров для заявки на картинке нет: ни поддержки ниже цены, ни сопротивления выше — ждать"])


class Http(unittest.IsolatedAsyncioTestCase):
    URL = "/api/owner/terminal/shot"

    async def asyncSetUp(self):
        self.rows = walk(400)
        self.raw = data(picture(self.rows[300:370], DARK))
        for p in (mock.patch.object(shot_api, "_owner", lambda request, perm="corp.read": 1),
                  mock.patch.object(shot_api, "audit", lambda *a, **k: None),
                  mock.patch.object(shot_api, "_rows", lambda uid, symbol, tf: (self.rows, "Kraken"))):
            p.start()
            self.addCleanup(p.stop)
        app = web.Application(middlewares=[_errors], client_max_size=64 * 1024)      # предел сервера, как на production
        shot_api.routes(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addCleanup(self.client.close)

    async def test_picture_above_the_common_limit_is_accepted(self):
        noise = np.random.default_rng(2).integers(-2, 3, (640, 1200, 3))             # лёгкий шум: PNG становится большим
        arr = np.clip(np.asarray(picture(self.rows[300:370], DARK)).astype(int) + noise, 0, 255).astype(np.uint8)
        raw = data(Image.fromarray(arr))
        self.assertGreater(len(raw), 64 * 1024)
        r = await self.client.post(self.URL + "?symbol=BTC/USD&tf=4h", data=raw)
        body = await r.json()
        self.assertEqual(r.status, 200, body)
        self.assertTrue(body["image"].startswith("data:image/"))
        self.assertTrue(body["matched"])
        self.assertIn("цены точные", body["about"])
        self.assertIn("(Kraken)", body["about"])                                  # источник свечей назван

    async def test_without_coin_and_with_unavailable_venue(self):
        body = await (await self.client.post(self.URL, data=self.raw)).json()
        self.assertIn("не указаны", body["about"])
        with mock.patch.object(shot_api, "_rows", side_effect=OSError("сеть")), self.assertLogs("signal_desk.shot_api", "WARNING"):
            body = await (await self.client.post(self.URL + "?symbol=BTC/USD&tf=4h", data=self.raw)).json()
        self.assertFalse(body["matched"])
        self.assertIn("недоступны", body["about"])

    async def test_refusals(self):
        for q, raw, status in (("", b"text", 422), ("", b"0" * (shot_read.MAX_BYTES + 1), 413), ("?symbol=BTC/USD", self.raw, 400),
                               ("?symbol=PEPE/USD&tf=4h", self.raw, 400), ("?symbol=BTC/USD&tf=1m", self.raw, 400)):
            with self.subTest(q=q, status=status):
                self.assertEqual((await self.client.post(self.URL + q, data=raw)).status, status)

    async def test_only_the_owner(self):
        mock.patch.stopall()
        from miniapp.security import ApiError

        def deny(request, perm="corp.read"):
            raise ApiError(403, "Недостаточно прав.", "forbidden")
        with mock.patch.object(shot_api, "_owner", deny):
            self.assertEqual((await self.client.post(self.URL, data=self.raw)).status, 403)


if __name__ == "__main__":
    unittest.main()
