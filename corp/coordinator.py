"""AI Coordinator (детерминированный): принимает задание, выбирает модули, проверяет доступность данных, создаёт
задачи в оркестраторе, собирает результаты, передаёт их независимому валидатору и риск-менеджеру и строит отчёт.

Координатор не вызывает LLM. Будущее использование LLM — только через ограниченный интерфейс
(corp/ai_provider.py: белый список задач, проверка схемы ответа, без инструментов и торговых прав).
Координатор никогда не разрешает реальные сделки: `trading_permission` в отчёте всегда "none".
"""
from __future__ import annotations

from datetime import datetime, timezone

from corp import sources
from corp.orchestrator import TaskSpec

KINDS = {"macro_brief": "Макро-бриф по официальным источникам",
         "calendar": "Календарь экономических публикаций (BLS, FOMC)",
         "market_review": "Обзор рынка BTC/ETH/SOL-USD (личный режим владельца, Gemini)",
         "trading_research": "Торговое исследование: рынок → гипотезы → бэктест → Скептик → риск → портфель → "
                             "виртуальное исполнение → результаты → финансовый контроль (личный режим)",
         "news_scan": "Официальные ленты: ФРС, EIA, ЕЦБ (новостной аналитик)",
         "director_review": "Обзор директора: состояние отделов, недостающие данные, план с бюджетом",
         "global_markets": "Глобальные рынки: облигации США, доллар, нефть и газ, металлы и сырьё (официальные "
                           "источники) → межрыночный анализ",
         "onchain_review": "On-chain обзор: пул Uniswap v3 ETH/USDC, объём DEX, ликвидность, крупные потоки без "
                           "атрибуции адресов, активность сети (личный режим)",
         "arbitrage_watch": "Наблюдение арбитража на реальных стаканах: Gemini ↔ Binance.US и треугольные циклы Gemini "
                            "(личный режим, только сводки без цен)"}
#: короткие названия рядов для раздела «изменения»
SERIES_TITLES = {"CUUR0000SA0": "CPI-U (индекс, без сез. корр.)", "CUSR0000SA0": "CPI-U (индекс, с сез. корр.)",
                 "CUUR0000SA0L1E": "Core CPI (индекс)", "LNS14000000": "Безработица США, %",
                 "EFFR": "EFFR, %", "FFR_TARGET_LOW": "Нижняя граница цели ФРС, %",
                 "FFR_TARGET_HIGH": "Верхняя граница цели ФРС, %", "HICP_EA_RCH_A": "HICP еврозоны г/г, %"}
_COLLECTORS = (  # (имя задачи, агент, источник)
    ("collect_bls", "data_center.bls_collector", "bls"),
    ("collect_nyfed", "data_center.nyfed_collector", "nyfed"),
    ("load_fomc", "data_center.fed_calendar", "fed_board"),
    ("collect_eurostat", "data_center.eurostat_collector", "eurostat"),
)


class Coordinator:
    AGENT = "ai_management.ai_coordinator"
    REGULATORY = "regulatory.regulatory_monitor"

    def __init__(self, orchestrator, registry):
        self.orch, self.registry = orchestrator, registry

    def plan(self, kind: str, params: dict) -> dict:
        """Какие модули возможны сейчас и чего нет (проверка ДО создания задач)."""
        if kind not in KINDS:
            raise ValueError(f"неизвестное задание {kind}")
        avail, missing = [], []
        for name, agent, src in _COLLECTORS:
            if not self.registry.runnable(agent):
                missing.append({"module": name, "reason": "агент выключен или не реализован"})
            elif not sources.allowed(src, "collect"):
                missing.append({"module": name, "reason": f"источник {src}: {sources.SOURCES[src].status}"})
            else:
                avail.append((name, agent))
        for key in ("ecb",):
            missing.append({"module": f"collect_{key}", "reason": sources.SOURCES[key].note})
        regulatory = self.registry.runnable(self.REGULATORY) and sources.allowed("fed_board", "collect")
        if not regulatory:
            missing.append({"module": "regulatory_scan", "reason": "регуляторный монитор выключен или лента "
                                                                   "не разрешена"})
        return {"kind": kind, "collectors": avail, "missing": missing, "regulatory": regulatory}

    def last_brief_as_of(self) -> int | None:
        """as_of последнего успешного макро-брифа (точка отсчёта для «изменений с прошлого отчёта»)."""
        for w in self.orch.workflows(is_owner=True, limit=200):
            if w["kind"] == "macro_brief" and w["status"] == "succeeded":
                r = self.orch.result(w["workflow_id"], "risk_review")
                if r and r.get("as_of_ms"):
                    return int(r["as_of_ms"])
        return None

    def submit(self, kind: str, *, owner_user_id: int | None, params: dict | None = None,
               idempotency_key: str | None = None, require_owner_approval: bool = False) -> dict:
        params = dict(params or {})
        params.setdefault("as_of_ms", None)
        if kind == "calendar":
            return self._submit_calendar(owner_user_id=owner_user_id, params=params, idempotency_key=idempotency_key)
        if kind == "news_scan":
            return self.orch.submit("news_scan", [TaskSpec("news_scan", "intelligence.news_analyst", priority=8,
                                                           input=params, max_attempts=2, backoff_s=2.0)],
                                    owner_user_id=owner_user_id, params=params, idempotency_key=idempotency_key,
                                    deadline_s=params.get("deadline_s", 300))
        if kind == "director_review":
            # Только локальные данные корпорации (без внешних источников) — поэтому годится как контролируемый
            # живой workflow для проверки ворот владельца на staging (approve/reject/pause/resume).
            tasks, deps = [], ()
            if require_owner_approval:
                tasks.append(TaskSpec("owner_approval", "owner_office.owner_approval", requires_approval=True,
                                      input=params))
                deps = ("owner_approval",)
            tasks.append(TaskSpec("director_review", "ai_management.ai_director", deps=deps, priority=3,
                                  input={"submit": False, **params}, max_attempts=1))
            return self.orch.submit("director_review", tasks,
                                    owner_user_id=owner_user_id, params=params, idempotency_key=idempotency_key,
                                    deadline_s=params.get("deadline_s", 3600 if require_owner_approval else 120))
        if kind == "arbitrage_watch":
            from corp import arbitrage_desk
            from market_data import rights, source_policy
            if owner_user_id is None or not source_policy.owner_scope_allowed(owner_user_id):
                raise PermissionError("наблюдение арбитража доступно только владельцу (личный режим)")
            rights.require("private_research")
            return self.orch.submit("arbitrage_watch", arbitrage_desk.task_specs(params), owner_user_id=owner_user_id,
                                    params=params, idempotency_key=idempotency_key,
                                    deadline_s=params.get("deadline_s", 600))
        if kind == "onchain_review":
            from corp import onchain
            from market_data import rights, source_policy
            if owner_user_id is None or not source_policy.owner_scope_allowed(owner_user_id):
                raise PermissionError("on-chain обзор доступен только владельцу (личный режим)")
            rights.require("private_research")
            return self.orch.submit("onchain_review", onchain.task_specs(params), owner_user_id=owner_user_id,
                                    params=params, idempotency_key=idempotency_key,
                                    deadline_s=params.get("deadline_s", 300))
        if kind == "global_markets":
            from corp.global_desk import task_specs
            return self.orch.submit("global_markets", task_specs(params), owner_user_id=owner_user_id, params=params,
                                    idempotency_key=idempotency_key, deadline_s=params.get("deadline_s", 900))
        if kind in ("market_review", "trading_research"):
            return self._submit_market(owner_user_id=owner_user_id, params=params, idempotency_key=idempotency_key,
                                       kind=kind)
        params.setdefault("changes_since_ms", self.last_brief_as_of())
        p = self.plan(kind, params)
        if not p["collectors"]:
            raise RuntimeError("нет доступных источников данных — задание не создано")
        names = [n for n, _ in p["collectors"]]
        tasks = [TaskSpec(n, a, priority=10, input=params, max_attempts=3, backoff_s=2.0) for n, a in p["collectors"]]
        tasks += [
            TaskSpec("macro_analysis", "intelligence.macro_analyst", deps=tuple(names), priority=5, input=params),
            TaskSpec("mi_coordination", "intelligence.market_intelligence_coordinator", deps=("macro_analysis",),
                     priority=5, input=params),
            TaskSpec("independent_validation", "risk.independent_validator",
                     deps=("mi_coordination", "macro_analysis", *names), priority=5, input=params),
            TaskSpec("risk_review", "risk.risk_manager", deps=("independent_validation",), priority=5, input=params),
        ]
        extra = ()
        if p["regulatory"]:              # регуляторные публикации — параллельно, прямо в отчёт (не в расчёты)
            tasks.append(TaskSpec("regulatory_scan", self.REGULATORY, priority=8, input=params, max_attempts=2,
                                  backoff_s=2.0))
            extra = ("regulatory_scan",)
        last = "risk_review"
        if require_owner_approval:
            tasks.append(TaskSpec("owner_approval", "owner_office.owner_approval", deps=(last,),
                                  requires_approval=True, input=params))
            last = "owner_approval"
        deps = (last, "risk_review") if last != "risk_review" else ("risk_review",)
        tasks.append(TaskSpec("owner_report", self.AGENT, deps=deps + extra, priority=5,
                              input={**params, "plan_missing": p["missing"]}))
        return self.orch.submit(kind, tasks, owner_user_id=owner_user_id, params=params,
                                idempotency_key=idempotency_key, deadline_s=params.get("deadline_s", 600))

    def _submit_calendar(self, *, owner_user_id, params, idempotency_key) -> dict:
        """Лёгкий workflow: календарь BLS (1 запрос) + статический календарь FOMC → отчёт о ближайших событиях."""
        tasks, deps = [], []
        for name, agent, src in (("collect_bls_calendar", "data_center.bls_collector", "bls"),
                                 ("load_fomc_calendar", "data_center.fed_calendar", "fed_board")):
            if self.registry.runnable(agent) and sources.allowed(src, "collect"):
                tasks.append(TaskSpec(name, agent, priority=10, input=params, max_attempts=3, backoff_s=2.0))
                deps.append(name)
        if not tasks:
            raise RuntimeError("нет доступных источников календаря — задание не создано")
        tasks.append(TaskSpec("calendar_report", self.AGENT, deps=tuple(deps), priority=5, input=params))
        return self.orch.submit("calendar", tasks, owner_user_id=owner_user_id, params=params,
                                idempotency_key=idempotency_key, deadline_s=params.get("deadline_s", 300))


    def _submit_market(self, *, owner_user_id, params, idempotency_key, kind: str = "market_review") -> dict:
        """Обзор рынка и торговое исследование — только владельцу (личный режим): проверка ДО создания задач."""
        from corp import market_desk, trading_desk
        from market_data import rights, source_policy
        if owner_user_id is None or not source_policy.owner_scope_allowed(owner_user_id):
            raise PermissionError("обзор рынка (данные Gemini) доступен только владельцу")
        rights.require("private_market_intelligence")
        specs = market_desk.task_specs(params)
        if kind == "trading_research":
            rights.require("private_research")
            rights.require("private_paper_trading")
            specs = trading_desk.task_specs(params)
        missing = sorted({t.agent_id for t in specs if not self.registry.runnable(t.agent_id)})
        if missing:
            raise RuntimeError("агенты выключены или не реализованы: " + ", ".join(missing))
        return self.orch.submit(kind, specs, owner_user_id=owner_user_id, params=params,
                                idempotency_key=idempotency_key,
                                deadline_s=params.get("deadline_s", 900 if kind == "market_review" else 1800))


def _fmt_ts(ms) -> str:
    if ms is None:
        return "—"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _fmt_v(v) -> str:
    return "нет значения" if v is None else f"{v:g}"


def _changes_lines(ch: dict | None) -> list[str]:
    if not ch:
        return []
    out = ["", f"Изменения с прошлого отчёта (по времени получения системой, с {_fmt_ts(ch['since_ms'])}):"
           if not ch["first_collection"] else "", ]
    if ch["first_collection"]:
        return ["", f"Изменения: первый сбор — получено значений {ch['counts']['new']}, пересмотров "
                    f"{ch['counts']['revision']} (список не приводится)."]
    if not ch["items"]:
        return out + ["• новых значений и пересмотров нет"]
    for c in ch["items"]:
        t = SERIES_TITLES.get(c["series"], c["series"])
        if c["kind"] == "revision":
            out.append(f"• пересмотр: {t} за {c['period']}: {_fmt_v(c['prev_value'])} → {_fmt_v(c['value'])} "
                       f"(версия {c['vintage']})")
        else:
            out.append(f"• новое значение: {t} за {c['period']}: {_fmt_v(c['value'])}")
    if ch["truncated"]:
        out.append(f"• … всего новых {ch['counts']['new']}, пересмотров {ch['counts']['revision']}")
    return out


def build_calendar_report(store, *, workflow_id: str, as_of_ms: int, horizon_days: int = 14,
                          collectors: dict | None = None) -> dict:
    cal = store.calendar(as_of_ms, horizon_days * 86_400_000)
    events = [{"date": _fmt_ts(e["scheduled_ms"])[:10] if e["time_basis"] == "date_only" else _fmt_ts(e["scheduled_ms"]),
               "title": e["title"], "kind": e["kind"], "source": e["source"], "time_basis": e["time_basis"],
               "url": e["url"]} for e in cal["upcoming"]]
    lines = [f"Календарь публикаций на {horizon_days} дней · данные на {_fmt_ts(as_of_ms)}", ""]
    lines += [f"• {e['date']} — {e['title']} ({e['source']})" for e in events] or ["• событий нет"]
    down = [k for k, v in (collectors or {}).items() if isinstance(v, dict) and v.get("status") == "unavailable"]
    if down:
        lines += ["", "Недоступно: " + ", ".join(f"{k} ({(collectors or {})[k].get('reason')})" for k in down)]
    lines += ["", "Время FOMC известно только с точностью до даты; время BLS — из официального календаря (ICS).",
              "Календарь не является прогнозом и не содержит торговых выводов."]
    return {"report_kind": "calendar", "sections": {"as_of": _fmt_ts(as_of_ms), "upcoming": events,
                                                    "horizon_days": horizon_days,
                                                    "collectors": list((collectors or {}).keys()),
                                                    "unavailable": down},
            "text": "\n".join(lines), "trading_permission": "none"}


def _regulatory_section(reg: dict | None) -> dict | None:
    if reg is None:
        return None
    items = sorted(reg.get("items", []), key=lambda i: -(i.get("publication_ms") or 0))
    return {"status": reg.get("status", "ok"), "reason": reg.get("reason"), "method": reg.get("method"),
            "legal_opinion": False, "note": "заголовки из официальной ленты; классификация по ключевым словам — "
                                            "не юридическое заключение; тексты документов не проверялись",
            "items": [{k: i.get(k) for k in ("regulator", "jurisdiction", "title", "original_link", "event_type",
                                             "potential_significance", "affected_assets", "publication_ms",
                                             "confirmation_status")} for i in items[:8]],
            "relevant": [i["title"] for i in items if i.get("event_type") in ("crypto_assets", "monetary_policy")][:5],
            "skipped_regulators": [s["key"] for s in reg.get("skipped_regulators", [])]}


def build_report(risk: dict, *, workflow_id: str, as_of_ms: int, plan_missing: list, collectors: dict,
                 regulatory: dict | None = None) -> dict:
    sections = {
        "summary": {"workflow_id": workflow_id, "as_of": _fmt_ts(as_of_ms), "trading_permission": "none",
                    "validation_verdict": risk["validation"]["verdict"],
                    "publishable_to_owner": risk["publishable_to_owner"]},
        "observations": [o["text"] for o in risk["observations"]],
        "sources": [{"source": c.get("source"), "url": c.get("url"), "fetched": _fmt_ts(c.get("fetched_ms")),
                     "attribution": c.get("attribution"), "values_seen": c.get("values_seen"),
                     "new_vintages": c.get("new_vintages"), "revisions": c.get("revisions")}
                    for c in collectors.values()],
        "upcoming_events": [f"{_fmt_ts(e['scheduled_ms']) if e['time_basis'] != 'date_only' else _fmt_ts(e['scheduled_ms'])[:10]}"
                            f" — {e['title']} ({e['source']})" for e in risk["calendar_upcoming"][:12]],
        "missing_data": risk["missing_data"] + plan_missing,
        "not_concluded": risk["not_concluded"],
        "limitations": risk["constraints"] + [risk["publication_time_note"]],
        "validation_checks": risk["validation"]["checks"],
        "regulatory": _regulatory_section(regulatory),
        "changes": risk.get("changes"),
    }
    lines = [f"Отчёт владельцу · макро-бриф · данные на {sections['summary']['as_of']}",
             f"Проверка: {sections['summary']['validation_verdict']}; торговых разрешений нет.", "", "Наблюдения:"]
    lines += [f"• {t}" for t in sections["observations"]] or ["• нет проверенных наблюдений"]
    lines += ["", "Ближайшие публикации:"] + [f"• {u}" for u in sections["upcoming_events"]]
    lines += ["", "Нет данных:"] + [f"• {m.get('indicator') or m.get('module')}"
                                    f"{' ' + m['period'] if m.get('period') else ''}: {m.get('reason')}"
                                    for m in sections["missing_data"]]
    lines += _changes_lines(sections["changes"])
    reg = sections["regulatory"]
    if reg is not None:
        lines += ["", "Регуляторные публикации (официальные ленты; ключевые слова — не юридическое заключение):"]
        if reg["status"] != "ok":
            lines.append(f"• лента недоступна: {reg['reason']}")
        lines += [f"• {_fmt_ts(i['publication_ms'])[:10]} · {i['regulator'].replace('Board of Governors of the ', '')}"
                  f" · {i['title']} [{i['event_type']}]" for i in reg["items"][:5]]
        if reg["skipped_regulators"]:
            lines.append("• не опрашивались (условия не подтверждены или нужен владелец): "
                         + ", ".join(reg["skipped_regulators"]))
    lines += ["", "Не делалось:"] + [f"• {x}" for x in sections["not_concluded"]]
    lines += ["", "Источники:"] + [f"• {s['attribution']} — получено {s['fetched']}" for s in sections["sources"]]
    return {"report_kind": "macro_brief", "sections": sections, "text": "\n".join(lines), "trading_permission": "none"}
