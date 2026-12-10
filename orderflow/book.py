"""Локальный стакан L2 Gemini по потоку `{symbol}@depth` (обновления раз в секунду; `@depth@100ms` — опционально).

Семантика (документация developer.gemini.com/websocket/streams + замер 2026-12-10):
- подключение с параметром `?snapshot=-1` — первое сообщение `depthUpdate` по символу содержит ВЕСЬ стакан
  (тысячи уровней, U == u); документация: снимок «to initialize your local orderbook state»;
- далее сообщения несут АБСОЛЮТНЫЕ количества изменённых уровней, «0» — удаление уровня;
- непрерывность (замер): U следующего сообщения == u предыдущего; первое сообщение после снимка может
  перекрываться со снимком (U < u_snapshot ≤ u). Правило применения (как у бирж с U/u):
  u ≤ last_u — устаревшее/повтор (пропуск); U ≤ last_u < u — применяется; U > last_u — РАЗРЫВ → ресинхронизация
  (новый снимок возможен только переподключением).
Исчезновение уровня из стакана — это факт изменения стакана, а не доказательство исполнения заявки.
"""
from __future__ import annotations

from dataclasses import dataclass, field

BANDS_BPS = (10, 50, 100)          # глубина в пределах ±X б.п. от середины
WALL_BAND_BPS = 100                # поиск крупнейшего уровня в пределах ±1 %


@dataclass
class Book:
    symbol: str
    bids: dict[float, float] = field(default_factory=dict)
    asks: dict[float, float] = field(default_factory=dict)
    last_u: int | None = None
    synced: bool = False
    awaiting_snapshot: bool = True
    counters: dict = field(default_factory=lambda: {"snapshots": 0, "applied": 0, "stale": 0, "gaps": 0,
                                                    "invalid": 0})

    def reset(self) -> None:
        """Перед новым подключением: состояние недостоверно до следующего снимка."""
        self.bids.clear()
        self.asks.clear()
        self.last_u = None
        self.synced = False
        self.awaiting_snapshot = True

    @staticmethod
    def _levels(side) -> list[tuple[float, float]] | None:
        out = []
        for lv in side or []:
            try:
                p, q = float(lv[0]), float(lv[1])
            except (TypeError, ValueError, IndexError):
                return None
            if q < 0 or p < 0 or (p == 0 and q > 0):
                return None
            if p == 0:                       # Gemini присылает ["0.00000","0"] — удаление несуществующего уровня
                continue
            out.append((p, q))
        return out

    def apply(self, msg: dict) -> str:
        """'snapshot' | 'applied' | 'stale' | 'gap' | 'invalid' | 'ignored' (ждём снимок)."""
        try:
            U, u = int(msg["U"]), int(msg["u"])
        except (KeyError, TypeError, ValueError):
            self.counters["invalid"] += 1
            return "invalid"
        b, a = self._levels(msg.get("b")), self._levels(msg.get("a"))
        if b is None or a is None or U > u:
            self.counters["invalid"] += 1
            return "invalid"
        if self.awaiting_snapshot:
            self.bids = {p: q for p, q in b if q > 0}
            self.asks = {p: q for p, q in a if q > 0}
            self.last_u, self.synced, self.awaiting_snapshot = u, True, False
            self.counters["snapshots"] += 1
            return "snapshot"
        if not self.synced:
            return "ignored"
        if u <= self.last_u:
            self.counters["stale"] += 1
            return "stale"
        if U > self.last_u:
            self.synced = False
            self.counters["gaps"] += 1
            return "gap"
        for book, side in ((self.bids, b), (self.asks, a)):
            for p, q in side:
                if q == 0:
                    book.pop(p, None)
                else:
                    book[p] = q
        self.last_u = u
        self.counters["applied"] += 1
        return "applied"

    # ── срезы ──
    def best(self) -> tuple[float | None, float | None, float | None, float | None]:
        if not self.bids or not self.asks:
            return None, None, None, None
        bp, ap = max(self.bids), min(self.asks)
        return bp, self.bids[bp], ap, self.asks[ap]

    def features(self) -> dict | None:
        """Срез для посекундной записи. None — стакан не синхронизирован или пуст/перекрещен."""
        if not self.synced:
            return None
        bp, bq, ap, aq = self.best()
        if bp is None or bp >= ap:
            return None
        mid = (bp + ap) / 2
        out = {"bid": bp, "bid_qty": bq, "ask": ap, "ask_qty": aq, "n_bids": len(self.bids),
               "n_asks": len(self.asks), "last_u": self.last_u}
        for bps in BANDS_BPS:
            lo, hi = mid * (1 - bps / 1e4), mid * (1 + bps / 1e4)
            out[f"bid_d{bps}"] = sum(q for p, q in self.bids.items() if p >= lo)
            out[f"ask_d{bps}"] = sum(q for p, q in self.asks.items() if p <= hi)
        lo, hi = mid * (1 - WALL_BAND_BPS / 1e4), mid * (1 + WALL_BAND_BPS / 1e4)
        wb = [(q, p) for p, q in self.bids.items() if p >= lo]
        wa = [(q, p) for p, q in self.asks.items() if p <= hi]
        out["n_bid_band"], out["n_ask_band"] = len(wb), len(wa)
        out["wall_bid_q"], out["wall_bid_p"] = max(wb) if wb else (None, None)
        out["wall_ask_q"], out["wall_ask_p"] = max(wa) if wa else (None, None)
        return out
