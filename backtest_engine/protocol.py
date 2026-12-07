"""Режимы прогона и защита от повторного использования проверочных данных.

Режимы (результаты разделяются и подписываются в отчёте):
- `demo`         — демонстрация движка (синтетика или сценарии); не является исследованием;
- `research`     — исследование на разрешённых исторических данных; периоды могли использоваться раньше —
                   результат НЕ является независимой проверкой (так и подписывается);
- `confirmatory` — подтверждающая проверка: только исторические данные, только по ЗАРАНЕЕ зарегистрированному
                   протоколу (хеш фиксирует стратегию, параметры, данные, период, издержки, лимиты и пороги),
                   только на периоде, который НИКОГДА не использовался (журнал периодов Strategy Lab, любой
                   таймфрейм). После прогона период записывается в журнал — повторная «проверка» на нём невозможна.
Перебор параметров на подтверждающем периоде запрещён: параметры берутся только из протокола.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field

MODES = ("demo", "research", "confirmatory")


class ProtocolError(Exception):
    pass


@dataclass(frozen=True)
class Protocol:
    title: str
    strategies: tuple                  # ((имя, версия, параметры-json), ...)
    source: str
    market: str
    symbols: tuple
    tf: str
    start_ms: int
    end_ms: int
    execution: dict
    risk: dict
    success_criteria: dict             # пороги, заданные ДО прогона
    seed: int = 7
    notes: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["strategies"] = [list(s) for s in self.strategies]
        d["symbols"] = list(self.symbols)
        return d

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, default=str).encode()).hexdigest()[:24]


def strategies_spec(strategies) -> tuple:
    return tuple((s.name, getattr(s, "version", ""), json.dumps(getattr(s, "params", {}), sort_keys=True))
                 for s in strategies)


def check_mode(mode: str, *, labels: list[str], registry=None, protocol: Protocol | None = None,
               store=None, source: str = "", market: str = "", symbols: list[str] | None = None,
               start_ms: int = 0, end_ms: int = 0, strategies=None, execution: dict | None = None,
               risk: dict | None = None, owner_user_id: int | None = None) -> dict:
    """Проверить, допустим ли режим. Возвращает сведения о повторном использовании периода для отчёта."""
    if mode not in MODES:
        raise ProtocolError(f"режим должен быть одним из {MODES}")
    overlaps = []
    if registry is not None and symbols and source:
        overlaps = registry.overlaps(source=source, market=market, symbols=symbols, start_ms=start_ms, end_ms=end_ms)
    info = {"mode": mode, "period_reused": bool(overlaps), "overlaps": len(overlaps),
            "independent": False, "labels": labels}
    if mode == "demo":
        return info
    if "historical" not in labels or len(labels) != 1:
        raise ProtocolError("research/confirmatory — только на исторических данных (синтетика — режим demo)")
    if mode == "research":
        return info
    # confirmatory
    if protocol is None or store is None:
        raise ProtocolError("подтверждающая проверка без заранее зарегистрированного протокола запрещена")
    reg = store.protocol(protocol.hash, owner_user_id)
    if reg is None:
        raise ProtocolError("протокол не зарегистрирован заранее (или принадлежит другому владельцу)")
    if store.protocol_used(protocol.hash):
        raise ProtocolError("по этому протоколу уже был подтверждающий прогон — повтор запрещён")
    actual = {"source": source, "market": market, "symbols": sorted(s.upper() for s in symbols or []),
              "start_ms": int(start_ms), "end_ms": int(end_ms), "strategies": [list(x) for x in strategies_spec(strategies or [])],
              "execution": execution, "risk": risk}
    want = protocol.to_dict()
    expect = {"source": want["source"], "market": want["market"], "symbols": sorted(s.upper() for s in want["symbols"]),
              "start_ms": want["start_ms"], "end_ms": want["end_ms"], "strategies": want["strategies"],
              "execution": want["execution"], "risk": want["risk"]}
    diff = [k for k in expect if json.dumps(expect[k], sort_keys=True, default=str) !=
            json.dumps(actual[k], sort_keys=True, default=str)]
    if diff:
        raise ProtocolError(f"прогон не совпадает с протоколом: {', '.join(diff)}")
    if registry is None:
        raise ProtocolError("нужен журнал периодов (registry), чтобы доказать, что период не использовался")
    if overlaps:
        raise ProtocolError(f"период уже использовался ({len(overlaps)} записей журнала) — подтверждение на нём "
                            "невозможно")
    info["independent"] = True
    return info


def record_confirmatory_usage(registry, *, source: str, market: str, symbols: list[str], tf: str, start_ms: int,
                              end_ms: int, protocol_hash: str) -> int:
    for s in symbols:
        registry.record_usage(source=source, market=market, symbol=s, tf=tf, segment="phase05_confirmatory",
                              start_ms=start_ms, end_ms=end_ms, note=f"protocol {protocol_hash}")
    return len(symbols)
