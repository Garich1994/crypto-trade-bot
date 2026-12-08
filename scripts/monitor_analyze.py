"""Разбор замеров наблюдения v2 (Phase 07.3). Только стандартная библиотека: запускается на хосте сервера.

    python3 monitor_analyze.py logs   --cursor FILE --logs FILE [--forbidden h1,h2] [--allowed h3]
    python3 monitor_analyze.py conns  --tcp /proc/PID/net/tcp [--tcp ...] [--forbidden ...] [--allowed ...]
    python3 monitor_analyze.py window --csv samples.csv --window window [--interval 300] [--stopped FILE] [--now EPOCH]

Различаются:
- УПОМИНАНИЕ запрещённого источника в журнале (например, уведомление политики «fapi отключён») — не нарушение;
- ПОПЫТКА обращения в журнале (ошибка соединения, URL с путём, HTTP-метод рядом с хостом) — нарушение;
- СОЕДИНЕНИЕ из сетевого пространства контейнера с IP запрещённого хоста (таблица /proc/PID/net/tcp) — нарушение;
  IP, который одновременно принадлежит разрешённому хосту (общий CDN), считается неоднозначным, а не нарушением.
Окно наблюдения полное, только если оно истекло, замеры покрывают ≥ 95 % ожидаемых, нет пропуска длиннее трёх
интервалов, первый и последний замер у границ окна, журналы полные, наблюдение не остановлено досрочно.
"""
from __future__ import annotations

import argparse
import csv
import ipaddress
import json
import re
import socket
import sys
import time

FORBIDDEN = ("api.binance.com", "fapi.binance.com", "dapi.binance.com", "stream.binance.com", "api.bybit.com",
             "stream.bybit.com", "www.okx.com", "okx.com", "api.kraken.com", "ws.kraken.com",
             "api.exchange.coinbase.com", "exchange.coinbase.com", "api.coinbase.com")
ALLOWED = ("data-api.binance.vision", "api.telegram.org")

_TS = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\s?(.*)$")
_ATTEMPT = re.compile(r"cannot connect to host|clientconnectorerror|clientresponseerror|connection (?:refused|reset)|"
                      r"timed? ?out|https?://[^\s/]+/\S|status[=: ]\d{3}", re.I)
_METHOD = re.compile(r"\b(?:GET|POST|PUT|DELETE|CONNECT)\b")          # HTTP-метод — только заглавными


def _host_re(hosts) -> re.Pattern:
    return re.compile(r"(?<![\w.-])(" + "|".join(re.escape(h) for h in sorted(hosts, key=len, reverse=True)) +
                      r")(?![\w-])", re.I)


def classify_logs(lines, forbidden=FORBIDDEN, cursor: str | None = None) -> dict:
    """Новые строки журнала (после cursor) → счётчики и новый cursor. Строки — `docker logs --timestamps`."""
    hre = _host_re(forbidden)
    out = {"lines": 0, "mention": 0, "attempt": 0, "cursor": cursor, "examples": []}
    for raw in lines:
        m = _TS.match(raw.rstrip("\n"))
        ts, text = (m.group(1), m.group(2)) if m else (None, raw.rstrip("\n"))
        if cursor and ts and ts <= cursor:          # уже учтено в прошлом замере (--since включает границу)
            continue
        out["lines"] += 1
        if ts and (out["cursor"] is None or ts > out["cursor"]):
            out["cursor"] = ts
        hm = hre.search(text)
        if not hm:
            continue
        rest = text[:hm.start()] + " " + text[hm.end():]
        is_attempt = (bool(_ATTEMPT.search(rest)) or bool(_METHOD.search(rest))
                      or bool(re.search(re.escape(hm.group(1)) + r"(?::\d+)?/\S", text, re.I)))
        out["attempt" if is_attempt else "mention"] += 1
        if len(out["examples"]) < 3:
            out["examples"].append(("attempt: " if is_attempt else "mention: ") + text[:160])
    return out


def parse_proc_net_tcp(text: str) -> list[tuple[str, int, str]]:
    """Строки /proc/PID/net/tcp(6) → [(удалённый IP, порт, состояние hex)] без слушающих сокетов."""
    out = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4 or parts[3] == "0A":      # 0A = LISTEN
            continue
        addr, port = parts[2].split(":")
        if len(addr) == 8:
            ip = socket.inet_ntoa(bytes.fromhex(addr)[::-1])
        else:
            b = bytes.fromhex(addr)
            ip = str(ipaddress.IPv6Address(b"".join(b[i:i + 4][::-1] for i in range(0, 16, 4))))
            if ip.startswith("::ffff:"):
                ip = ip[7:]
        if ip in ("0.0.0.0", "::", "127.0.0.1", "::1"):
            continue
        out.append((ip, int(port, 16), parts[3]))
    return out


def resolve(hosts) -> dict[str, set[str]]:
    res: dict[str, set[str]] = {}
    for h in hosts:
        try:
            res[h] = {ai[4][0] for ai in socket.getaddrinfo(h, 443, proto=socket.IPPROTO_TCP)}
        except OSError:
            res[h] = set()
    return res


def check_conns(conns, forbidden_ips: dict[str, set[str]], allowed_ips: dict[str, set[str]]) -> dict:
    allowed = set().union(*allowed_ips.values()) if allowed_ips else set()
    out = {"conns": len(conns), "forbidden": 0, "ambiguous": 0, "hosts": []}
    for ip, port, _st in conns:
        hit = sorted(h for h, ips in forbidden_ips.items() if ip in ips)
        if not hit:
            continue
        if ip in allowed:
            out["ambiguous"] += 1
        else:
            out["forbidden"] += 1
            out["hosts"].extend(f"{h}:{port}" for h in hit)
    return out


def analyze_window(rows: list[dict], start: int, end: int, interval: int, now: int,
                   stopped_early: bool = False) -> dict:
    """Полнота окна наблюдения по замерам (поле epoch) и признакам из CSV."""
    eps = sorted(int(r["epoch"]) for r in rows if str(r.get("epoch", "")).isdigit())
    upto = min(now, end)
    expected = max(1, (upto - start) // interval + 1) if upto >= start else 0
    in_win = [e for e in eps if start <= e <= end]
    gaps = []
    prev = start
    for e in in_win + ([upto] if upto > (in_win[-1] if in_win else start) else []):
        if e - prev > 1.5 * interval:
            gaps.append({"from": prev, "to": e, "min": round((e - prev) / 60, 1)})
        prev = e
    coverage = round(100.0 * min(len(in_win), expected) / expected, 2) if expected else 0.0
    reasons = []
    if now < end:
        reasons.append("окно ещё не истекло")
    if stopped_early:
        reasons.append("наблюдение остановлено досрочно")
    if not in_win:
        reasons.append("нет замеров")
    else:
        if in_win[0] - start > 1.5 * interval:
            reasons.append(f"первый замер через {round((in_win[0] - start) / 60, 1)} мин после начала")
        if now >= end and end - in_win[-1] > 1.5 * interval:
            reasons.append(f"последний замер за {round((end - in_win[-1]) / 60, 1)} мин до конца")
    if coverage < 95.0:
        reasons.append(f"покрытие {coverage}% < 95%")
    long_gaps = [g for g in gaps if g["to"] - g["from"] > 3 * interval]
    if long_gaps:
        reasons.append(f"пропусков длиннее {3 * interval // 60} мин: {len(long_gaps)}")
    bad_logs = sum(1 for r in rows if r.get("log_complete") == "0")
    if bad_logs:
        reasons.append(f"неполные журналы в {bad_logs} замерах")
    ver_bad = sum(1 for r in rows if r.get("version_ok") == "0" or r.get("git_head_ok") == "0" or r.get("image_ok") == "0")
    status = "complete" if not reasons else ("running" if reasons == ["окно ещё не истекло"] else "incomplete")
    return {"samples": len(in_win), "expected": expected, "coverage_pct": coverage, "gaps": gaps,
            "max_gap_min": max((g["min"] for g in gaps), default=0.0), "log_incomplete_samples": bad_logs,
            "version_mismatch_samples": ver_bad, "status": status, "reasons": reasons}


def _cli(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    lg = sub.add_parser("logs")
    lg.add_argument("--logs", required=True)
    lg.add_argument("--cursor", required=True)
    lg.add_argument("--forbidden", default=",".join(FORBIDDEN))
    cn = sub.add_parser("conns")
    cn.add_argument("--tcp", action="append", default=[])
    cn.add_argument("--forbidden", default=",".join(FORBIDDEN))
    cn.add_argument("--allowed", default=",".join(ALLOWED))
    wn = sub.add_parser("window")
    wn.add_argument("--csv", required=True)
    wn.add_argument("--window", required=True)
    wn.add_argument("--interval", type=int, default=300)
    wn.add_argument("--stopped")
    wn.add_argument("--now", type=int)
    a = ap.parse_args(argv)
    if a.cmd == "logs":
        try:
            cur = open(a.cursor, encoding="utf-8").read().strip() or None
        except OSError:
            cur = None
        with open(a.logs, encoding="utf-8", errors="replace") as fh:
            r = classify_logs(fh, [h for h in a.forbidden.split(",") if h], cur)
        if r["cursor"]:
            with open(a.cursor, "w", encoding="utf-8") as fh:
                fh.write(r["cursor"])
        print(r["lines"], r["mention"], r["attempt"])
        for ex in r["examples"]:
            print("#", ex, file=sys.stderr)
        return 0
    if a.cmd == "conns":
        conns, read_ok = [], 0
        for p in a.tcp:                       # tcp6 может отсутствовать (контейнер без IPv6) — это не ошибка
            try:
                conns += parse_proc_net_tcp(open(p, encoding="ascii").read())
                read_ok += 1
            except OSError:
                pass
        if not read_ok:
            print("? ? ?")
            return 0
        r = check_conns(conns, resolve([h for h in a.forbidden.split(",") if h]),
                        resolve([h for h in a.allowed.split(",") if h]))
        print(r["conns"], r["forbidden"], r["ambiguous"])
        if r["hosts"]:
            print("#", " ".join(sorted(set(r["hosts"]))), file=sys.stderr)
        return 0
    s, e = map(int, open(a.window, encoding="utf-8").read().split()[:2])
    rows = list(csv.DictReader(open(a.csv, encoding="utf-8")))
    stopped = bool(a.stopped) and __import__("os").path.exists(a.stopped)
    print(json.dumps(analyze_window(rows, s, e, a.interval, a.now or int(time.time()), stopped), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
