"""On-Chain Analyst (`intelligence.onchain_analyst`): факты публичного блокчейна о пуле Uniswap v3 и сети.

Что считает (по снимку `snapshot` — переданному во входе задачи или собранному адаптерами):
- состояние пула: liquidity, sqrtPriceX96 → цена, tick (с проверкой согласованности цены и tick);
- активность DEX: объём и число сделок (события Swap), добавление/изъятие ликвидности (Mint/Burn);
- изменения ликвидности: между снимками состояния и по ликвидности, записанной в каждом событии Swap;
- крупные потоки: крупные Swap/Mint/Burn и переводы токена (Transfer) с порогом в USD по цене Chainlink;
- активность сети: время блока, base fee, число транзакций в блоке, заполнение газом;
- аномалии: робастная z-оценка (медиана/MAD) потоков по интервалам блоков, резкие падения ликвидности;
- сводка движения капитала через пул.

Правила:
- адреса — только адреса: владельцы, биржи, фонды НЕ приписываются (подтверждённой атрибуции в системе нет);
  каждый адрес выводится как {"address": ..., "attribution": "none"}, метки из входа игнорируются;
- источники и права — Source Policy: состояние и события пула — `uniswap_v3` (PublicNode RPC, без ключей),
  цена в USD — `chainlink` (только личный режим владельца, `owner_scope`). Нет права или узел не отвечает —
  раздел помечается недоступным с причиной; цена или поток не выдумываются;
- переводы токена собираются только с пулом в роли отправителя или получателя (в рамках основания политики
  `uniswap_v3` — данные пулов); общий мониторинг переводов токена требует отдельного решения владельца;
- результат — аналитика для владельца; не прогноз, не рекомендация, торгового разрешения нет.
"""
from __future__ import annotations

import asyncio
import math
import statistics
import time
from collections import deque
from typing import Mapping, Sequence

from market_data import rights, source_policy
from market_data.adapters.evm import signed, words
from market_data.adapters.uniswap import LOG_CHUNK, SEL, SWAP_TOPIC, sqrt_price_to_price
from market_data.errors import MarketDataError

AGENT_ID = "intelligence.onchain_analyst"
# keccak256 сигнатур событий (проверены независимой реализацией keccak):
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"   # Transfer(address,address,uint256)
MINT_TOPIC = "0x7a53080ba414158be7ec69b987b5fb7d07dee101fe85488f0853ae16239d0bde"       # Mint(address,address,int24,int24,uint128,uint256,uint256)
BURN_TOPIC = "0x0c396cd989a39f4459b5fa1aed6a9a8dcdbc45908acfd67e028cd568da98982c"       # Burn(address,int24,int24,uint128,uint256,uint256)
POOL_TOPICS = (SWAP_TOPIC, MINT_TOPIC, BURN_TOPIC)

ATTRIBUTION = "none"
ATTRIBUTION_POLICY = ("адреса показываются только как адреса: владельцы, биржи и фонды не приписываются без "
                      "подтверждённой атрибуции (её в системе нет); метки адресов из входных данных игнорируются")
LABEL = ("On-chain аналитика (личный режим владельца): факты публичного блокчейна; не прогноз и не рекомендация, "
         "торгового разрешения нет.")
Z_THRESHOLD = 3.5            # робастная z (Iglewicz–Hoaglin)
LIQ_DROP = 0.20              # падение активной ликвидности ≥ 20 % между наблюдениями — отмечается
DEFAULT_LARGE_USD = 250_000.0
MIN_BUCKETS = 8


# ============================================================================================ разбор
def _int(x) -> int:
    if isinstance(x, int):
        return x
    if isinstance(x, str):
        return int(x, 16) if x.startswith(("0x", "0X")) else int(x)
    raise ValueError(f"не число: {x!r}")


def address(a: str) -> dict:
    """Адрес как есть, без атрибуции."""
    s = str(a or "").lower()
    if s.startswith("0x") and len(s) > 42:          # 32-байтовая тема лога → последние 20 байт
        s = "0x" + s[-40:]
    return {"address": s, "attribution": ATTRIBUTION}


def tick_to_price(tick: int, dec0: int, dec1: int) -> float:
    return 1.0001 ** tick * 10 ** (dec0 - dec1)


def _base_price(meta: Mapping, p01: float) -> float:
    """Цена базового актива в котируемом (token0 в token1 → при необходимости обращается)."""
    if meta["base_is_token0"]:
        return p01
    return 1.0 / p01 if p01 > 0 else math.nan


def pool_state(meta: Mapping, *, sqrt_price_x96: int, tick: int, liquidity: int, block: int | None = None,
               ts: float | None = None) -> dict:
    """Состояние пула: цена из sqrtPriceX96, проверка по tick (tick — округлённый вниз логарифм цены)."""
    p = _base_price(meta, sqrt_price_to_price(int(sqrt_price_x96), meta["dec0"], meta["dec1"]))
    pt = _base_price(meta, tick_to_price(int(tick), meta["dec0"], meta["dec1"]))
    consistent = bool(p > 0 and pt > 0 and abs(pt / p - 1) < 2.5e-4)      # шаг tick = 1 б.п.
    return {"block": block, "ts": ts, "sqrt_price_x96": int(sqrt_price_x96), "tick": int(tick),
            "liquidity": int(liquidity), "price": p, "price_from_tick": pt, "tick_consistent": consistent}


def state_from_rpc(meta: Mapping, slot0_hex: str, liquidity_hex: str, block: int | None = None,
                   ts: float | None = None) -> dict:
    w = words(slot0_hex)
    if len(w) < 2:
        raise ValueError("slot0: неполный ответ")
    return pool_state(meta, sqrt_price_x96=w[0], tick=signed(w[1]), liquidity=words(liquidity_hex)[0],
                      block=block, ts=ts)


def parse_pool_log(log: Mapping, meta: Mapping) -> dict | None:
    """Swap / Mint / Burn пула Uniswap v3 → событие; прочие логи — None.
    Знак сумм — с точки зрения пула: > 0 — поступило в пул, < 0 — ушло из пула."""
    topics = [str(t).lower() for t in (log.get("topics") or [])]
    if not topics or log.get("removed"):
        return None
    t0 = topics[0]
    w = words(log.get("data") or "0x")
    bdec, qdec = (meta["dec0"], meta["dec1"]) if meta["base_is_token0"] else (meta["dec1"], meta["dec0"])
    base = {"block": _int(log["blockNumber"]), "log_index": _int(log.get("logIndex", 0)),
            "tx": log.get("transactionHash"),
            "ts": _int(log["blockTimestamp"]) if log.get("blockTimestamp") is not None else None}

    def split(a0, a1):
        b, q = (a0, a1) if meta["base_is_token0"] else (a1, a0)
        return b / 10 ** bdec, q / 10 ** qdec
    if t0 == SWAP_TOPIC and len(w) >= 5 and len(topics) >= 3:
        b, q = split(signed(w[0]), signed(w[1]))
        p = _base_price(meta, sqrt_price_to_price(w[2], meta["dec0"], meta["dec1"]))
        return {**base, "kind": "swap", "base_delta": b, "quote_delta": q, "price": p, "liquidity": w[3],
                "tick": signed(w[4]), "addresses": {"sender": address(topics[1]), "recipient": address(topics[2])}}
    if t0 == MINT_TOPIC and len(w) >= 4 and len(topics) >= 4:
        b, q = split(w[2], w[3])
        return {**base, "kind": "mint", "base_delta": b, "quote_delta": q, "liquidity_delta": w[1],
                "tick_lower": signed(_int(topics[2])), "tick_upper": signed(_int(topics[3])),
                "addresses": {"lp": address(topics[1]), "sender": address("0x" + format(w[0], "040x"))}}
    if t0 == BURN_TOPIC and len(w) >= 3 and len(topics) >= 4:
        b, q = split(w[1], w[2])
        # Burn уменьшает ликвидность; токены начисляются позиции и выводятся отдельным Collect
        return {**base, "kind": "burn", "base_delta": -b, "quote_delta": -q, "liquidity_delta": -w[0],
                "tick_lower": signed(_int(topics[2])), "tick_upper": signed(_int(topics[3])),
                "addresses": {"lp": address(topics[1])}}
    return None


def parse_transfer(log: Mapping, token: Mapping) -> dict | None:
    """ERC-20 Transfer (3 темы; у ERC-721 их 4 — не разбирается). `token` = {symbol, decimals}."""
    topics = [str(t).lower() for t in (log.get("topics") or [])]
    if len(topics) != 3 or topics[0] != TRANSFER_TOPIC or log.get("removed"):
        return None
    w = words(log.get("data") or "0x")
    if not w:
        return None
    return {"kind": "transfer", "token": token["symbol"], "amount": w[0] / 10 ** int(token["decimals"]),
            "block": _int(log["blockNumber"]), "log_index": _int(log.get("logIndex", 0)),
            "tx": log.get("transactionHash"), "addresses": {"from": address(topics[1]), "to": address(topics[2])}}


# ============================================================================================ статистика
def robust_z(values: Sequence[float]) -> list[float]:
    """z = 0.6745·(x − медиана)/MAD; при MAD = 0 — через среднее абсолютное отклонение (×1.2533);
    если разброса нет вовсе — нули."""
    x = [float(v) for v in values]
    if not x:
        return []
    med = statistics.median(x)
    dev = [abs(v - med) for v in x]
    mad = statistics.median(dev)
    if mad > 0:
        return [0.6745 * (v - med) / mad for v in x]
    mean_ad = sum(dev) / len(dev)
    if mean_ad > 0:
        return [(v - med) / (1.2533 * mean_ad) for v in x]
    return [0.0 for _ in x]


def _valuer(snapshot: Mapping, meta: Mapping, ref_price: float | None):
    """Оценка сумм: USD по цене Chainlink базового актива; котируемый токен — через цену пула в базовом
    (USDC не приравнивается к USD). Без цены Chainlink — в котируемом токене пула с явной меткой."""
    up = (snapshot.get("usd_price") or {})
    usd_base = up.get("price") if isinstance(up.get("price"), (int, float)) and up.get("price") > 0 else None
    if usd_base is not None:
        unit = "USD"
        src = f"{up.get('source', 'chainlink')} {meta['base']}/USD"

        def val(b, q):              # у Swap обе стороны ≈ равны по стоимости — берётся большая
            qb = (abs(q) / ref_price) if (ref_price and ref_price > 0) else 0.0
            return max(abs(b), qb) * usd_base
    else:
        unit = meta["quote"]
        src = f"цена пула {meta['base']}/{meta['quote']} (не USD)"

        def val(b, q):
            return max(abs(b) * (ref_price or 0.0), abs(q))
    return val, unit, src, usd_base


def _price_ref(states: Sequence[Mapping], events: Sequence[Mapping]) -> float | None:
    for s in reversed(list(states)):
        if s.get("price") and s["price"] > 0:
            return float(s["price"])
    for e in reversed(list(events)):
        if e.get("kind") == "swap" and e.get("price", 0) > 0:
            return float(e["price"])
    return None


def dex_activity(events: Sequence[Mapping], value) -> dict:
    sw = [e for e in events if e["kind"] == "swap"]
    mi = [e for e in events if e["kind"] == "mint"]
    bu = [e for e in events if e["kind"] == "burn"]
    vol_base = sum(abs(e["base_delta"]) for e in sw)
    into = sum(e["base_delta"] for e in sw if e["base_delta"] > 0)
    out = -sum(e["base_delta"] for e in sw if e["base_delta"] < 0)
    return {"swaps": len(sw), "mints": len(mi), "burns": len(bu), "volume_base": vol_base,
            "volume_value": sum(value(e["base_delta"], e["quote_delta"]) for e in sw),
            "base_into_pool": into, "base_out_of_pool": out, "net_base_into_pool": into - out,
            "liquidity_added_value": sum(value(e["base_delta"], 0) + value(0, e["quote_delta"]) for e in mi),
            "liquidity_removed_value": sum(value(e["base_delta"], 0) + value(0, e["quote_delta"]) for e in bu),
            "liquidity_units_net": sum(e.get("liquidity_delta", 0) for e in mi + bu)}


def bucketize(events: Sequence[Mapping], from_block: int, to_block: int, bucket_blocks: int, value) -> list[dict]:
    """Потоки по интервалам блоков в покрытом диапазоне. Интервал без событий — ноль (логи диапазона получены
    полностью, отсутствие событий — факт, а не пропуск данных)."""
    if to_block < from_block or bucket_blocks <= 0:
        return []
    first = from_block // bucket_blocks
    last = to_block // bucket_blocks
    out = {k: {"bucket": k, "from_block": max(k * bucket_blocks, from_block),
               "to_block": min((k + 1) * bucket_blocks - 1, to_block), "swaps": 0, "volume_value": 0.0,
               "net_base_into_pool": 0.0, "liquidity_net_value": 0.0} for k in range(first, last + 1)}
    for e in events:
        k = e["block"] // bucket_blocks
        if k not in out:
            continue
        b = out[k]
        if e["kind"] == "swap":
            b["swaps"] += 1
            b["volume_value"] += value(e["base_delta"], e["quote_delta"])
            b["net_base_into_pool"] += e["base_delta"]
        elif e["kind"] in ("mint", "burn"):
            v = value(e["base_delta"], 0) + value(0, e["quote_delta"])
            b["liquidity_net_value"] += v if e["kind"] == "mint" else -v
    return [out[k] for k in sorted(out)]


def flow_anomalies(buckets: Sequence[Mapping], threshold: float = Z_THRESHOLD) -> dict:
    if len(buckets) < MIN_BUCKETS:
        return {"status": "insufficient_data", "reason": f"интервалов {len(buckets)} < {MIN_BUCKETS}", "flagged": []}
    flagged = []
    for field in ("volume_value", "net_base_into_pool", "liquidity_net_value"):
        z = robust_z([b[field] for b in buckets])
        for b, zz in zip(buckets, z):
            if abs(zz) >= threshold:
                flagged.append({"bucket_from_block": b["from_block"], "bucket_to_block": b["to_block"],
                                "metric": field, "value": b[field], "robust_z": round(zz, 2)})
    return {"status": "ok", "method": f"робастная z (медиана/MAD), порог |z| ≥ {threshold}",
            "buckets": len(buckets), "flagged": flagged}


def liquidity_changes(states: Sequence[Mapping], events: Sequence[Mapping], drop: float = LIQ_DROP) -> dict:
    """Ряд активной ликвидности: снимки состояния + значение liquidity после каждого Swap (по блоку и индексу)."""
    pts = [(s["block"] if s.get("block") is not None else -1, -1, int(s["liquidity"]), "state", s.get("tick"))
           for s in states]
    pts += [(e["block"], e["log_index"], int(e["liquidity"]), "swap", e.get("tick"))
            for e in events if e["kind"] == "swap"]
    pts.sort(key=lambda p: (p[0], p[1]))
    if len(pts) < 2:
        return {"status": "insufficient_data", "observations": len(pts), "drops": []}
    burns = [(e["block"], e["log_index"]) for e in events if e["kind"] == "burn"]
    drops, ch = [], []
    for a, b in zip(pts, pts[1:]):
        if a[2] <= 0:
            continue
        c = b[2] / a[2] - 1
        ch.append(c)
        if c <= -drop:
            # наблюдаемые причины (без домыслов): Burn между наблюдениями и/или смена tick (переход границ позиций)
            burn_between = any((a[0], a[1]) < x <= (b[0], b[1]) for x in burns)
            tick_change = (b[4] - a[4]) if (a[4] is not None and b[4] is not None) else None
            drops.append({"from_block": a[0], "to_block": b[0], "change_pct": round(c * 100, 2), "via": b[3],
                          "burn_between": burn_between, "tick_change": tick_change})
    first, last = pts[0][2], pts[-1][2]
    z = robust_z([math.log1p(c) for c in ch if c > -1]) if ch else []
    return {"status": "ok", "observations": len(pts), "first": first, "last": last,
            "change_pct": round((last / first - 1) * 100, 4) if first > 0 else None,
            "max_drop_pct": round(min(ch) * 100, 4) if ch else None, "drop_threshold_pct": drop * 100,
            "drops": drops, "extreme_changes": sum(1 for v in z if abs(v) >= Z_THRESHOLD),
            "note": "активная ликвидность зависит от текущего tick: переход цены через границы позиций меняет её "
                    "без Mint/Burn; ликвидность, добавленная и изъятая вокруг одной сделки (Mint → Swap → Burn), "
                    "тоже даёт резкие скачки — это факт ряда, а не тревога"}


def large_flows(events: Sequence[Mapping], transfers: Sequence[Mapping], value, threshold: float,
                meta: Mapping, ref_price: float | None) -> list[dict]:
    out = []
    for e in events:
        if e["kind"] == "swap":
            v = value(e["base_delta"], e["quote_delta"])
        else:
            v = value(e["base_delta"], 0) + value(0, e["quote_delta"])
        if v >= threshold:
            out.append({"kind": e["kind"], "block": e["block"], "tx": e.get("tx"), "value": round(v, 2),
                        "base_delta": e["base_delta"], "quote_delta": e["quote_delta"],
                        "addresses": {k: address(a["address"]) for k, a in e["addresses"].items()},
                        "attribution": ATTRIBUTION})
    for t in transfers:
        if t["token"] in (meta.get("base_token"), meta["base"]):
            v = value(t["amount"], 0)
        elif t["token"] == meta["quote"]:
            v = value(0, t["amount"])
        else:
            continue                                     # курса нет — не оценивается
        if v >= threshold:
            out.append({"kind": "transfer", "token": t["token"], "amount": t["amount"], "block": t["block"],
                        "tx": t.get("tx"), "value": round(v, 2),
                        "addresses": {k: address(a["address"]) for k, a in t["addresses"].items()},
                        "attribution": ATTRIBUTION})
    out.sort(key=lambda r: -r["value"])
    return out


def chain_activity(blocks: Sequence[Mapping]) -> dict:
    rows = []
    for b in blocks:
        try:
            n, ts = _int(b["number"]), _int(b["timestamp"])
        except (KeyError, ValueError, TypeError):
            continue
        txc = b.get("tx_count")
        if txc is None and isinstance(b.get("transactions"), list):
            txc = len(b["transactions"])
        fee = b.get("baseFeePerGas")
        used, lim = b.get("gasUsed"), b.get("gasLimit")
        rows.append({"number": n, "ts": ts, "tx_count": txc,
                     "base_fee_gwei": _int(fee) / 1e9 if fee is not None else None,
                     "gas_util": (_int(used) / _int(lim)) if (used is not None and lim and _int(lim) > 0) else None})
    rows.sort(key=lambda r: r["number"])
    if len(rows) < 2:
        return {"status": "insufficient_data", "blocks": len(rows)}
    bt = [(b["ts"] - a["ts"]) / (b["number"] - a["number"]) for a, b in zip(rows, rows[1:]) if b["number"] > a["number"]]
    txs = [r["tx_count"] for r in rows if r["tx_count"] is not None]
    fees = [r["base_fee_gwei"] for r in rows if r["base_fee_gwei"] is not None]
    util = [r["gas_util"] for r in rows if r["gas_util"] is not None]
    tz = robust_z(txs) if len(txs) >= MIN_BUCKETS else []
    return {"status": "ok", "blocks": len(rows), "from_block": rows[0]["number"], "to_block": rows[-1]["number"],
            "block_time_mean_s": round(sum(bt) / len(bt), 3) if bt else None,
            "block_time_median_s": round(statistics.median(bt), 3) if bt else None,
            "base_fee_gwei_last": fees[-1] if fees else None,
            "base_fee_gwei_median": statistics.median(fees) if fees else None,
            "tx_per_block_median": statistics.median(txs) if txs else None,
            "tx_per_block_mean": round(sum(txs) / len(txs), 2) if txs else None,
            "gas_util_median": round(statistics.median(util), 4) if util else None,
            "tx_count_anomalies": [{"block": r["number"], "tx_count": r["tx_count"], "robust_z": round(z, 2)}
                                   for r, z in zip([r for r in rows if r["tx_count"] is not None], tz)
                                   if abs(z) >= Z_THRESHOLD]}


# ============================================================================================ анализ снимка
def analyze(snapshot: Mapping, *, large_threshold: float = DEFAULT_LARGE_USD, bucket_blocks: int = 25) -> dict:
    """Полный отчёт по снимку. Отсутствующий раздел помечается, а не заполняется."""
    meta = snapshot.get("pool")
    if not meta or not {"dec0", "dec1", "base_is_token0", "base", "quote"} <= set(meta):
        raise ValueError("снимок без описания пула (dec0, dec1, base_is_token0, base, quote)")
    states = [s if "price" in s else pool_state(meta, sqrt_price_x96=_int(s["sqrt_price_x96"]), tick=int(s["tick"]),
                                                  liquidity=_int(s["liquidity"]), block=s.get("block"), ts=s.get("ts"))
              for s in (snapshot.get("pool_states") or [])]
    events = list(snapshot.get("events") or [])
    skipped = 0
    for lg in snapshot.get("logs") or []:
        e = parse_pool_log(lg, meta)
        if e is None:
            skipped += 1
        else:
            events.append(e)
    events.sort(key=lambda e: (e["block"], e["log_index"]))
    tok = {"symbol": meta.get("base_token", meta["base"]), "decimals": meta.get("base_decimals",
                                                                                 meta["dec0"] if meta["base_is_token0"]
                                                                                 else meta["dec1"])}
    transfers = list(snapshot.get("transfers") or [])
    for lg in snapshot.get("transfer_logs") or []:
        t = parse_transfer(lg, tok)
        if t is not None:
            transfers.append(t)
    ref = _price_ref(states, events)
    value, unit, val_src, usd_base = _valuer(snapshot, meta, ref)
    rng = snapshot.get("block_range") or {}
    blocks_seen = [e["block"] for e in events]
    fb = rng.get("from_block", min(blocks_seen) if blocks_seen else None)
    tb = rng.get("to_block", max(blocks_seen) if blocks_seen else None)
    buckets = bucketize(events, fb, tb, bucket_blocks, value) if fb is not None and tb is not None else []
    act = dex_activity(events, value)
    liq = liquidity_changes(states, events)
    big = large_flows(events, transfers, value, large_threshold, meta, ref)
    anom = flow_anomalies(buckets)
    if liq.get("drops"):
        anom = {**anom, "liquidity_drops": liq["drops"]}
    gaps = list(snapshot.get("gaps") or [])
    if usd_base is None:
        gaps.append("нет цены Chainlink: суммы — в котируемом токене пула, не в USD")
    if not events and not (snapshot.get("logs") or snapshot.get("events")):
        gaps.append("события пула не получены — объём и потоки не рассчитаны")
    summary = {
        "value_unit": unit, "valuation": val_src,
        "net_base_into_pool": act["net_base_into_pool"],
        "net_liquidity_value": act["liquidity_added_value"] - act["liquidity_removed_value"],
        "large_flows": len(big), "large_threshold": large_threshold,
        "text": (f"За блоки {fb}–{tb}: сделок {act['swaps']}, объём ≈ {act['volume_value']:,.0f} {unit}; "
                 f"в пул поступило {act['base_into_pool']:.4f} {meta['base']}, выведено {act['base_out_of_pool']:.4f} "
                 f"{meta['base']}; ликвидность: добавлено ≈ {act['liquidity_added_value']:,.0f}, изъято ≈ "
                 f"{act['liquidity_removed_value']:,.0f} {unit}; крупных потоков (≥ {large_threshold:,.0f} {unit}): "
                 f"{len(big)}.") if fb is not None else "событий нет — сводка потоков не рассчитана",
    }
    return {"agent": AGENT_ID, "status": "partial" if gaps else "ok", "chain": snapshot.get("chain"),
            "pool": {k: meta.get(k) for k in ("symbol", "address", "base", "quote", "fee")},
            "block_range": {"from_block": fb, "to_block": tb},
            "pool_state": states[-1] if states else None, "pool_states_observed": len(states),
            "dex_activity": act, "liquidity": liq, "large_flows": big, "anomalies": anom,
            "chain_activity": chain_activity(snapshot.get("blocks") or []),
            "capital_flow": summary, "usd_price": snapshot.get("usd_price"),
            "logs_skipped": skipped, "gaps": gaps, "attribution": ATTRIBUTION,
            "attribution_policy": ATTRIBUTION_POLICY, "label": LABEL, "trading_permission": "none",
            "sources": snapshot.get("sources") or []}


# ============================================================================================ сбор (сеть)
class RpcCollector:
    """Сбор снимка через существующие адаптеры (PublicNode RPC, без ключей). Вызывать ВНУТРИ owner_scope:
    цена Chainlink — источник только для личного режима. Права проверяются до сети."""

    def __init__(self, *, chain: str = "ethereum", symbol: str = "ETHUSDC", oracle_chain: str = "arbitrum",
                 blocks: int = 300, activity_blocks: int = 10, include_transfers: bool = True, uniswap=None,
                 chainlink=None):
        self.chain, self.symbol, self.oracle_chain = chain, symbol, oracle_chain
        self.blocks, self.activity_blocks, self.include_transfers = int(blocks), int(activity_blocks), include_transfers
        self.uniswap, self.chainlink = uniswap, chainlink

    async def _chunks(self, rpc, address_: str, topics: list, a: int, b: int) -> list:
        out, step = [], LOG_CHUNK.get(self.chain, 1000)
        while a <= b:
            e = min(b, a + step - 1)
            out.extend(await rpc.get_logs(address_, topics, a, e))
            a = e + 1
        return out

    async def collect(self) -> dict:
        from market_data.adapters.chainlink import ChainlinkAdapter
        from market_data.adapters.uniswap import UniswapV3Adapter
        source_policy.check("uniswap_v3", "private_research", "dex")
        own_u, own_c = self.uniswap is None, self.chainlink is None
        u = self.uniswap or UniswapV3Adapter(self.chain)
        gaps, sources = [], []
        try:
            m = dict(await u.meta(self.symbol))
            addr = m["address"]
            t0 = "0x" + (await u.rpc.eth_call(addr, SEL["token0"], ttl=86400))[0][-40:]
            t1 = "0x" + (await u.rpc.eth_call(addr, SEL["token1"], ttl=86400))[0][-40:]
            base_tok = t0 if m["base_is_token0"] else t1
            res = await u.rpc.batch([("eth_call", [{"to": addr, "data": SEL["slot0"]}, "latest"]),
                                     ("eth_call", [{"to": addr, "data": SEL["liquidity"]}, "latest"]),
                                     ("eth_getBlockByNumber", ["latest", False])])
            head, head_ts = _int(res[2]["number"]), _int(res[2]["timestamp"])
            state = state_from_rpc(m, res[0], res[1], block=head, ts=head_ts)
            pool = {**m, "symbol": self.symbol, "base_token_address": base_tok,
                    "base_decimals": m["dec0"] if m["base_is_token0"] else m["dec1"]}
            sources.append({"source": "uniswap_v3", "chain": self.chain, "via": "PublicNode RPC (без ключа)",
                            "policy": "uniswap_v3: private_research"})
            fb = max(0, head - self.blocks + 1)
            logs, transfer_logs = [], []
            try:
                logs = await self._chunks(u.rpc, addr, [list(POOL_TOPICS)], fb, head)
            except MarketDataError as e:
                gaps.append(f"события пула: {e}")
            if self.include_transfers:
                pool_topic = "0x" + "0" * 24 + addr[2:].lower()
                try:
                    for topics in ([TRANSFER_TOPIC, None, pool_topic], [TRANSFER_TOPIC, pool_topic]):
                        transfer_logs += await self._chunks(u.rpc, base_tok, topics, fb, head)
                except MarketDataError as e:
                    gaps.append(f"переводы токена с участием пула: {e}")
            blocks = []
            try:
                k = max(2, self.activity_blocks)
                raw = await u.rpc.batch([("eth_getBlockByNumber", [hex(n), False]) for n in range(head - k + 1, head + 1)])
                for b in raw:
                    if isinstance(b, dict):
                        blocks.append({"number": b.get("number"), "timestamp": b.get("timestamp"),
                                       "baseFeePerGas": b.get("baseFeePerGas"), "gasUsed": b.get("gasUsed"),
                                       "gasLimit": b.get("gasLimit"),
                                       "tx_count": len(b.get("transactions") or [])})
            except MarketDataError as e:
                gaps.append(f"активность сети: {e}")
            usd_price = None
            ok, why = source_policy.decision("chainlink", "private_research", "oracle")
            if not ok:
                gaps.append(f"цена Chainlink недоступна: {why}")
            else:
                c = self.chainlink or ChainlinkAdapter(self.oracle_chain)
                try:
                    q = await c.quote("oracle", f"{m['base']}USD")
                    usd_price = {"asset": m["base"], "price": q.last, "source": "chainlink",
                                 "chain": self.oracle_chain, "updated_at": q.exchange_ts / 1000.0,
                                 "note": "агрегированная цена оракула, не котировка биржи"}
                    sources.append({"source": "chainlink", "chain": self.oracle_chain,
                                    "via": "PublicNode RPC (без ключа)", "policy": "chainlink: private_research"})
                except MarketDataError as e:
                    gaps.append(f"цена Chainlink: {e}")
                finally:
                    if own_c:
                        await c.t.aclose()
            return {"chain": self.chain, "pool": pool, "pool_states": [state], "logs": logs,
                    "transfer_logs": transfer_logs, "blocks": blocks, "usd_price": usd_price,
                    "block_range": {"from_block": fb, "to_block": head}, "collected_at": time.time(),
                    "gaps": gaps, "sources": sources}
        finally:
            if own_u:
                await u.t.aclose()


# ============================================================================================ обработчик агента
def _unavailable(reason: str, **extra) -> dict:
    return {"agent": AGENT_ID, "status": "unavailable", "reason": reason, "attribution": ATTRIBUTION,
            "attribution_policy": ATTRIBUTION_POLICY, "label": LABEL, "trading_permission": "none", **extra}


class OnchainAnalyst:
    """Обработчик агента. `collector_factory(params) -> объект с async collect()`; по умолчанию — RpcCollector.
    Наблюдённые состояния пула хранятся в памяти процесса (до 200) для сравнения между запусками."""

    def __init__(self, collector_factory=None, *, history: int = 200):
        self.collector_factory = collector_factory or (lambda params: RpcCollector(**params))
        self._maxlen = history
        self.history: dict[str, deque] = {}           # адрес пула → наблюдённые состояния

    def h_onchain(self, ctx) -> dict:
        inp = dict(getattr(ctx, "input", None) or {})
        owner = getattr(ctx, "owner_user_id", None)
        if owner is None or not source_policy.owner_scope_allowed(owner):
            return _unavailable("только владелец (личный режим): Chainlink — источник только для владельца")
        for mode in ("private_research", "local_agents"):
            if not rights.allowed(mode):
                return _unavailable(f"режим {mode} выключен (market_data.rights)")
        large = float(inp.get("large_threshold") or DEFAULT_LARGE_USD)
        bucket = int(inp.get("bucket_blocks") or 25)
        snap = inp.get("snapshot") or (getattr(ctx, "inputs", None) or {}).get("onchain_snapshot")
        mode = "snapshot"
        if not snap:
            if inp.get("live") is False:
                return _unavailable("снимок не передан, сбор из сети выключен во входе задачи (live=false)")
            mode = "live"
            params = {k: inp[k] for k in ("chain", "symbol", "oracle_chain", "blocks", "activity_blocks",
                                          "include_transfers") if k in inp}
            try:
                collector = self.collector_factory(params)
            except (MarketDataError, ValueError) as e:
                return _unavailable(f"сборщик не создан: {e}")

            async def go():
                with source_policy.owner_scope(owner):
                    return await collector.collect()
            try:
                snap = asyncio.run(go())
            except source_policy.PolicyDenied as e:
                return _unavailable(f"Source Policy: {e}")
            except MarketDataError as e:
                return _unavailable(f"данные недоступны: {e}", error_code=getattr(e, "code", None))
            except (OSError, asyncio.TimeoutError, RuntimeError) as e:
                return _unavailable(f"сеть/узел недоступны: {type(e).__name__}: {e}")
        snap = dict(snap)
        pool_key = str(((snap.get("pool") or {}).get("address") or "?")).lower()
        hist = self.history.setdefault(pool_key, deque(maxlen=self._maxlen))
        prev = list(inp.get("previous_states") or []) + [dict(s) for s in hist]
        states = list(snap.get("pool_states") or [])
        if prev:
            seen = {s.get("block") for s in states}
            snap["pool_states"] = sorted([s for s in prev if s.get("block") not in seen] + states,
                                         key=lambda s: s.get("block") or -1)
        try:
            rep = analyze(snap, large_threshold=large, bucket_blocks=bucket)
        except (ValueError, KeyError, TypeError) as e:
            return _unavailable(f"снимок некорректен: {e}", mode=mode)
        for s in states:
            if isinstance(s, Mapping) and s.get("block") is not None:
                hist.append({k: s.get(k) for k in ("block", "ts", "sqrt_price_x96", "tick", "liquidity")})
        if hasattr(ctx, "limitations") and isinstance(ctx.limitations, list):
            ctx.limitations.extend(rep["gaps"])
        return {**rep, "mode": mode}


_DEFAULT = OnchainAnalyst()


def h_onchain(ctx) -> dict:
    """Обработчик агента `intelligence.onchain_analyst` (снимок из входа или сбор адаптерами в owner_scope)."""
    return _DEFAULT.h_onchain(ctx)


def task_specs(params: dict):
    """Задача workflow (одна, без зависимостей) — для подключения в Coordinator (см. docs/GLOBAL_PORTFOLIO_AND_ONCHAIN.md)."""
    from corp.orchestrator import TaskSpec
    return [TaskSpec("onchain_analysis", AGENT_ID, priority=5, input=params, max_attempts=2, backoff_s=5.0,
                     timeout_s=120)]
