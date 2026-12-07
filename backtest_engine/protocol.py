"""Режимы прогона, протокол и защита проверочных данных от повторного использования.

Режимы (результаты разделяются и подписываются в отчёте):
- `demo`         — демонстрация движка (синтетика или сценарии); не является исследованием;
- `research`     — исследование на разрешённых исторических данных; периоды могли использоваться раньше —
                   результат НЕ является независимой проверкой (так и подписывается);
- `confirmatory` — подтверждающая проверка: только по ЗАРАНЕЕ зарегистрированному протоколу и только на периоде,
                   который не использовался ни для одного из активов инструмента (`independence`).

Протокол (Phase 05.1 §6.1) фиксирует ВСЕ существенные параметры, и прогон сверяется с каждым:
таймфрейм, seed, стратегии (имя, версия, параметры, хеш исходного кода правила), источник, рынок, символы, период,
версия набора данных и (если известны заранее) хеши данных, параметры исполнения (включая задержку), риск,
конфигурация движка, правила инструментов, хеш кода движка, методология статистических проверок, критерии успеха,
вид проверки (историческая отложенная выборка / перспективная) и минимальная выборка. Любое расхождение —
отказ: менять параметры можно только регистрацией НОВОГО протокола до открытия проверочных данных.

Перебор параметров на подтверждающем периоде запрещён: параметры берутся только из протокола.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from backtest_engine import criteria as cr
from backtest_engine import independence as ind

MODES = ("demo", "research", "confirmatory")
KINDS = ("historical_holdout", "prospective")
ROOT = Path(__file__).resolve().parent.parent
#: Файлы, от которых зависит результат прогона (хеш кода). Изменение любого — новый протокол.
CODE_FILES = ("backtest_engine/*.py", "strategy_lab/strategies.py", "strategy_lab/features.py")
#: Параметры движка, влияющие на результат (контрольные точки и предохранители на результат не влияют).
ENGINE_MATERIAL = ("data_delay_ms", "close_at_end")


class ProtocolError(Exception):
    pass


# ---------------------------------------------------------------------------------------------- отпечатки
def code_hash(root: Path = ROOT) -> str:
    """Хеш исходного кода движка и правил стратегий (переводы строк нормализуются: Windows = Linux)."""
    h = hashlib.sha256()
    files: list[Path] = []
    for pat in CODE_FILES:
        files += sorted(root.glob(pat))
    for f in files:
        h.update(f.relative_to(root).as_posix().encode())
        h.update(b"\0")
        h.update(f.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()[:24]


def _src_sha(strategy) -> str:
    target = getattr(getattr(strategy, "spec", None), "mask", None) or getattr(strategy, "_fn", None) \
        or type(strategy)
    try:
        src = inspect.getsource(target)
    except (OSError, TypeError):
        src = getattr(target, "__qualname__", repr(target))
    return hashlib.sha256(src.encode()).hexdigest()[:16]


def strategies_spec(strategies) -> tuple:
    """((имя, версия, параметры-json, хеш исходного кода правила), ...) — в порядке передачи."""
    return tuple((s.name, str(getattr(s, "version", "")), json.dumps(getattr(s, "params", {}), sort_keys=True),
                  _src_sha(s)) for s in strategies)


def series_hash(s) -> str:
    """Хеш содержимого ряда: символ, таймфрейм, метка, источник и все значения OHLCV (включая NaN)."""
    h = hashlib.sha256(f"{s.symbol}|{s.tf}|{s.label}|{s.source}".encode())
    h.update(np.ascontiguousarray(s.open_time, dtype=np.int64).tobytes())
    for name in ("open", "high", "low", "close", "volume", "quote_volume"):
        h.update(np.ascontiguousarray(getattr(s, name), dtype=np.float64).tobytes())
    return h.hexdigest()[:24]


def data_hashes(series) -> dict:
    return {s.symbol.upper(): series_hash(s) for s in series}


def dataset_version(series) -> str | None:
    ids = sorted({str(s.dataset_id) for s in series if s.dataset_id})
    return ids[0] if len(ids) == 1 else (",".join(ids) if ids else None)


def engine_spec(cfg) -> dict:
    from backtest_engine.engine import EngineConfig
    d = asdict(cfg or EngineConfig())
    return {k: d[k] for k in ENGINE_MATERIAL}


def instruments_spec(instruments, symbols) -> dict:
    """Правила инструментов. Без явных правил — «auto» (выводятся из цены первого бара, детерминированно)."""
    rules = {}
    for sym in sorted(s.upper() for s in symbols):
        inst = (instruments or {}).get(sym)
        rules[sym] = "auto" if inst is None else asdict(inst)
    return rules


def methodology(*, n_boot: int, seed: int, robustness: bool, validation: dict | None = None) -> dict:
    """Методология статистических проверок (часть протокола)."""
    from backtest_engine import validation as vd
    return {"n_boot": int(n_boot), "seed": int(seed), "ci_level": 0.95, "ci_method": "stationary block bootstrap",
            "robustness": bool(robustness), "validation": vd.config(validation) if robustness else None,
            "criteria_rule": "all_must_pass"}


# ---------------------------------------------------------------------------------------------- протокол
@dataclass(frozen=True)
class Protocol:
    title: str
    strategies: tuple                  # strategies_spec(...)
    source: str
    market: str
    symbols: tuple
    tf: str
    start_ms: int
    end_ms: int
    execution: dict
    risk: dict
    success_criteria: dict             # пороги, заданные ДО прогона (criteria.normalize)
    seed: int = 7
    notes: str = ""
    extra: dict = field(default_factory=dict)
    engine: dict = field(default_factory=dict)
    instruments: dict = field(default_factory=dict)
    data: dict = field(default_factory=dict)        # {"dataset_version": ..., "hashes": {символ: хеш} | None}
    code_hash: str = ""
    methodology: dict = field(default_factory=dict)
    kind: str = "historical_holdout"
    min_days: float = 0.0
    min_trades: int = 0

    def __post_init__(self):
        if self.kind not in KINDS:
            raise ProtocolError(f"вид проверки — один из {KINDS}")

    def to_dict(self) -> dict:
        d = asdict(self)
        d["strategies"] = [list(s) for s in self.strategies]
        d["symbols"] = list(self.symbols)
        return d

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, default=str).encode()).hexdigest()[:24]


def make_protocol(*, title: str, strategies, source: str, market: str, symbols, tf: str, start_ms: int,
                  end_ms: int, success_criteria, execution=None, risk=None, engine_cfg=None, instruments=None,
                  n_boot: int = 500, seed: int = 7, robustness: bool = True, validation: dict | None = None,
                  dataset: str | None = None, hashes: dict | None = None, kind: str = "historical_holdout",
                  min_days: float = 0.0, min_trades: int = 0, notes: str = "") -> Protocol:
    """Собрать протокол из тех же объектов, что будут переданы прогону (чтобы ничего не забыть)."""
    from backtest_engine.execution import ExecutionConfig
    from backtest_engine.risk import RiskConfig
    cr.normalize(success_criteria)
    return Protocol(title=title, strategies=strategies_spec(strategies), source=source, market=market,
                    symbols=tuple(sorted(s.upper() for s in symbols)), tf=tf, start_ms=int(start_ms),
                    end_ms=int(end_ms), execution=(execution or ExecutionConfig()).to_dict(),
                    risk=(risk or RiskConfig()).to_dict(), success_criteria=success_criteria, seed=int(seed),
                    notes=notes, engine=engine_spec(engine_cfg), instruments=instruments_spec(instruments, symbols),
                    data={"dataset_version": dataset, "hashes": hashes}, code_hash=code_hash(),
                    methodology=methodology(n_boot=n_boot, seed=seed, robustness=robustness, validation=validation),
                    kind=kind, min_days=float(min_days), min_trades=int(min_trades))


MATERIAL = ("strategies", "source", "market", "symbols", "tf", "start_ms", "end_ms", "execution", "risk", "engine",
            "instruments", "dataset_version", "code_hash", "methodology", "seed")


def _material(d: dict) -> dict:
    out = {k: d.get(k) for k in MATERIAL if k != "dataset_version"}
    out["symbols"] = sorted(str(s).upper() for s in d.get("symbols") or [])
    out["strategies"] = [list(x) for x in d.get("strategies") or []]
    out["dataset_version"] = (d.get("data") or {}).get("dataset_version") if "data" in d else d.get("dataset_version")
    return out


def mismatches(protocol: Protocol, actual: dict) -> list[str]:
    want, got = _material(protocol.to_dict()), _material(actual)
    enc = lambda v: json.dumps(v, sort_keys=True, default=str)  # noqa: E731
    return [k for k in MATERIAL if enc(want[k]) != enc(got[k])]


# ---------------------------------------------------------------------------------------------- проверки
def usage_entries(registry, store=None) -> list[dict]:
    """Все записи журнала периодов + активные резервирования (ещё не записанные в журнал после сбоя)."""
    rows = list(registry.usage()) if registry is not None else []
    if store is not None:
        rows += store.reservation_periods()
    return rows


def assess_period(registry, store, *, source: str, market: str, symbols, start_ms: int, end_ms: int) -> dict:
    return ind.assess(usage_entries(registry, store), source=source, market=market, symbols=list(symbols),
                      start_ms=start_ms, end_ms=end_ms)


def check_mode(mode: str, *, labels: list[str], registry=None, store=None, source: str = "", market: str = "",
               symbols: list[str] | None = None, start_ms: int = 0, end_ms: int = 0) -> dict:
    """demo/research: допустим ли режим; сведения о повторном использовании периода (для отчёта и Скептика)."""
    if mode not in MODES:
        raise ProtocolError(f"режим должен быть одним из {MODES}")
    indep = None
    if registry is not None and symbols and source:
        indep = assess_period(registry, store, source=source, market=market, symbols=symbols, start_ms=start_ms,
                              end_ms=end_ms)
    info = {"mode": mode, "period_reused": bool(indep and not indep["economic_independent"]),
            "overlaps": indep["economic_overlaps"] if indep else 0, "independent": False, "labels": labels,
            "independence": indep}
    if mode == "demo":
        return info
    if "historical" not in labels or len(labels) != 1:
        raise ProtocolError("research/confirmatory — только на исторических данных (синтетика — режим demo)")
    if mode == "confirmatory":
        raise ProtocolError("подтверждающий режим — только через preflight_confirmatory (резервирование до данных)")
    return info


def preflight_confirmatory(protocol: Protocol | None, *, store, registry, owner_user_id: int, actual: dict,
                           now_ms: int | None = None) -> dict:
    """Проверки подтверждающего прогона ДО доступа к данным (данные ещё не загружены).

    `actual` — существенные параметры прогона (те же ключи, что MATERIAL), собранные из объектов прогона."""
    if protocol is None or store is None:
        raise ProtocolError("подтверждающая проверка без заранее зарегистрированного протокола запрещена")
    reg = store.protocol(protocol.hash, owner_user_id)
    if reg is None:
        raise ProtocolError("протокол не зарегистрирован заранее (или принадлежит другому владельцу)")
    if store.protocol_used(protocol.hash) or store.reservation_for(protocol.hash):
        raise ProtocolError("по этому протоколу уже был (или начат) подтверждающий прогон — повтор запрещён")
    diff = mismatches(protocol, actual)
    if diff:
        raise ProtocolError(f"прогон не совпадает с протоколом: {', '.join(diff)}")
    try:
        cr.normalize(protocol.success_criteria)
    except cr.CriteriaError as e:
        raise ProtocolError(f"критерии успеха протокола некорректны: {e}") from None
    if registry is None:
        raise ProtocolError("нужен журнал периодов (registry), чтобы доказать, что период не использовался")
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if protocol.end_ms > now:
        raise ProtocolError("период проверки ещё не завершён — подтверждение только по закрытым свечам")
    if protocol.kind == "prospective" and reg["created"] * 1000 >= protocol.start_ms:
        raise ProtocolError("перспективный протокол должен быть зарегистрирован ДО начала периода наблюдения")
    days = (protocol.end_ms - protocol.start_ms) / 86_400_000
    if protocol.min_days and days < protocol.min_days:
        raise ProtocolError(f"период {days:.0f} дн. меньше заявленного минимума {protocol.min_days:.0f}")
    indep = assess_period(registry, store, source=protocol.source, market=protocol.market,
                          symbols=protocol.symbols, start_ms=protocol.start_ms, end_ms=protocol.end_ms)
    if not indep["technical_independent"]:
        raise ProtocolError(f"период уже использовался для этого набора данных ({indep['same_dataset_overlaps']} "
                            "записей журнала) — подтверждение на нём невозможно")
    if not indep["economic_independent"]:
        raise ProtocolError(f"период уже использовался для тех же активов {indep['assets']} на другой бирже, "
                            f"рынке или таймфрейме ({indep['economic_overlaps']} записей) — это те же рыночные "
                            "события, подтверждение невозможно")
    return {"mode": "confirmatory", "period_reused": False, "overlaps": 0, "independent": True,
            "labels": ["historical"], "independence": indep, "protocol": protocol.hash, "kind": protocol.kind}


def verify_loaded(protocol: Protocol, series) -> list[str]:
    """Проверки ПОСЛЕ загрузки (данные уже открыты — период израсходован в любом случае)."""
    problems = []
    labels = sorted({s.label for s in series})
    if labels != ["historical"]:
        problems.append(f"метки данных {labels} — нужны только исторические")
    syms = sorted(s.symbol.upper() for s in series)
    if syms != sorted(protocol.symbols):
        problems.append(f"символы {syms} ≠ протокол {sorted(protocol.symbols)}")
    if any(s.tf != protocol.tf for s in series):
        problems.append("таймфрейм данных ≠ протокол")
    for s in series:
        if len(s) == 0:
            problems.append(f"{s.symbol}: нет данных")
            continue
        if int(s.open_time[0]) < protocol.start_ms or int(s.open_time[-1]) + s.step > protocol.end_ms:
            problems.append(f"{s.symbol}: данные выходят за период протокола")
    dv = dataset_version(series)
    want_dv = (protocol.data or {}).get("dataset_version")
    if want_dv is not None and dv != want_dv:
        problems.append(f"версия набора данных {dv} ≠ протокол {want_dv}")
    want_h = (protocol.data or {}).get("hashes")
    if want_h:
        got = data_hashes(series)
        bad = sorted(k for k in want_h if got.get(k.upper()) != want_h[k])
        if bad:
            problems.append(f"хеши данных не совпадают: {', '.join(bad)}")
    return problems


def record_confirmatory_usage(registry, *, source: str, market: str, symbols: list[str], tf: str, start_ms: int,
                              end_ms: int, protocol_hash: str, segment: str = "phase05_confirmatory",
                              reservation_id: str | None = None) -> int:
    note = f"protocol {protocol_hash}" + (f" reservation {reservation_id}" if reservation_id else "")
    for s in symbols:
        registry.record_usage(source=source, market=market, symbol=s, tf=tf, segment=segment,
                              start_ms=start_ms, end_ms=end_ms, note=note)
    return len(symbols)
