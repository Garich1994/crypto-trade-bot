#!/usr/bin/env python3
"""Внешняя проверка боевого сайта «снаружи» (только чтение, только публичные адреса, без секретов).

Используется:
  • GitHub Actions (`.github/workflows/uptime.yml`, каждые 15 минут) — бесплатный внешний мониторинг доступности;
  • разработчиком после деплоя — как проверка, что снаружи действительно та версия и закрыты личные данные.

  python scripts/uptime_check.py [--url https://pilot.soario.ai] [--expect-version ХЕШ] [--json]

Код возврата: 0 — все обязательные проверки пройдены, 1 — есть провал. Проверки, которые выполнить
не удалось, НЕ считаются пройденными (помечаются как «не проверено»).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

UA = "cryptopilot-uptime/1.0"


def fetch(url: str, method: str = "GET", headers: dict | None = None, body: bytes | None = None,
          timeout: float = 20.0):
    req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": UA, **(headers or {})})
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read(2_000_000)
            return r.status, dict(r.headers), data, (time.perf_counter() - t0) * 1000
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read(200_000), (time.perf_counter() - t0) * 1000
    except Exception as e:  # noqa: BLE001
        return None, {}, str(e).encode(), (time.perf_counter() - t0) * 1000


def js(data: bytes):
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


def run(base: str, expect_version: str | None) -> dict:
    base = base.rstrip("/")
    res: list[dict] = []

    def add(name, status, detail="", critical=True):
        res.append({"name": name, "status": status, "detail": detail, "critical": critical})

    # 1. Доступность и версия
    code, _, data, ms = fetch(base + "/healthz")
    d = js(data) or {}
    if code == 200 and d.get("ok") is True:
        add("healthz", "ok", f"200 за {ms:.0f} мс" + (f", версия {d['version']}" if d.get("version") else ""))
    else:
        add("healthz", "fail", f"код {code}: {data[:120].decode('utf-8', 'replace')}")
    code, _, data, ms = fetch(base + "/api/config")
    cfg = js(data) or {}
    ver = str(cfg.get("version") or "")
    if code == 200 and ver:
        if expect_version:
            okv = ver.startswith(expect_version[:7])
            add("version", "ok" if okv else "fail", f"{ver} (ожидалось {expect_version[:7]}…)")
        else:
            add("version", "info", ver, critical=False)
    else:
        add("version", "fail", f"код {code}")
    lat = [ms]

    # 2. Рыночные данные: сканер, свежесть, число пар
    code, _, data, ms = fetch(base + "/api/scan")
    lat.append(ms)
    sc = js(data) or {}
    if code == 451 and sc.get("policy_disabled") is True:
        # Показ рыночных данных отключён Source Policy (решение владельца) — это ожидаемое состояние, не сбой.
        add("scan", "ok", "показ рыночных данных отключён Source Policy (ожидаемо)")
    elif code == 200 and sc.get("ok"):
        n = len(sc.get("findings") or [])
        upd = sc.get("updated_at")
        age = None
        if upd:
            try:
                dt = datetime.fromisoformat(str(upd).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age = (datetime.now(timezone.utc) - dt).total_seconds()
            except Exception:  # noqa: BLE001
                age = None
        fresh = age is not None and age < 900
        add("scan", "ok" if (n > 0 and fresh) else "fail",
            f"находок {n}, возраст данных {'—' if age is None else f'{age:.0f} с'}")
    else:
        add("scan", "fail", f"код {code}")

    # 3. Личные данные снаружи без входа должны быть закрыты (ключевая проверка безопасности)
    for path in ("/api/paper/1", "/api/journal/1", "/api/alerts/1"):
        code, _, data, ms = fetch(base + path)
        add(f"private {path}", "ok" if code == 401 else "fail",
            f"код {code} (ожидалось 401)" + ("; ДАННЫЕ ОТДАЮТСЯ БЕЗ ВХОДА" if code == 200 else ""))
    code, _, data, _ = fetch(base + "/api/me/paper/open", "POST",
                             {"X-CP-Request": "1", "Content-Type": "application/json"}, b"{}")
    add("POST открытие позиции без входа", "ok" if code in (401, 403) else "fail", f"код {code}")

    # 4. Заголовки безопасности и cookie-практики
    code, hdr, _, ms = fetch(base + "/")
    lat.append(ms)
    low = {k.lower(): v for k, v in hdr.items()}
    add("главная страница", "ok" if code == 200 else "fail", f"код {code}, {ms:.0f} мс")
    add("CSP", "ok" if "content-security-policy" in low else "fail",
        "заголовок есть" if "content-security-policy" in low else "заголовка нет")
    add("nosniff", "ok" if low.get("x-content-type-options") == "nosniff" else "fail", "", critical=False)
    add("HSTS", "ok" if "strict-transport-security" in low else "fail", "", critical=False)

    good = [x for x in lat if x]
    p95 = sorted(good)[min(len(good) - 1, int(0.95 * len(good)))] if good else None
    ok_all = all(r["status"] in ("ok", "info") for r in res if r["critical"])
    return {"base": base, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "version": ver or None, "latency_ms_max": round(max(good)) if good else None,
            "latency_ms_p95": round(p95) if p95 else None, "ok": ok_all, "checks": res}


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="https://pilot.soario.ai")
    ap.add_argument("--expect-version")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    r = run(a.url, a.expect_version)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(f"Проверка {r['base']} · {r['checked_at']} · версия {r['version']}")
        for c in r["checks"]:
            mark = {"ok": "[ok]", "fail": "[x] ", "info": "[i] "}.get(c["status"], "[?] ")
            print(f"  {mark} {c['name']}: {c['detail']}")
        print("РЕЗУЛЬТАТ: " + ("ВСЁ В ПОРЯДКЕ" if r["ok"] else "ЕСТЬ ПРОВАЛЫ"))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
