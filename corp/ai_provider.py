"""Интерфейс AI-провайдеров с ограничениями. Сейчас работает только детерминированный провайдер.

Режимы: deterministic (по умолчанию, без моделей), local_open_source (Ollama-совместимый сервер на ПК владельца —
не на production), remote (внешний API — только после разрешения владельца и бюджета; сейчас запрещено, $0).
Подписки Claude Desktop / ChatGPT как серверный API не используются.

Ограниченный интерфейс (`LimitedAI`):
- только задачи из белого списка (`TASKS`), у каждой — схема входа и выхода;
- модель получает уже проверенные структурированные данные, а не доступ к базе, сети или инструментам;
- ответ проверяется по схеме и словарю запретов; при нарушении используется детерминированный результат;
- никаких торговых действий, ключей, исполнения ордеров; результат помечается провайдером (`produced_by`).

Где LLM действительно может пригодиться (оценка Phase 07): пересказ проверенного отчёта простым языком, перевод,
черновик ответа на вопрос владельца по уже собранным данным. Где НЕ нужен: сбор и проверка данных, расчёт
показателей, классификация по правилам, риск-гейты, оркестрация, анимация офиса.
"""
from __future__ import annotations

import os

FORBIDDEN = ("покупай", "продавай", "входи", "сигнал", "гарантированн", "buy now", "sell now")
TASKS = {
    "summarize_report": {"input": ("observations", "missing_data", "not_concluded"), "output": ("text",),
                         "max_chars": 2000},
}


class ProviderUnavailable(Exception):
    pass


class DeterministicProvider:
    name, kind = "deterministic", "algorithmic"

    def available(self) -> bool:
        return True

    def run(self, task: str, data: dict) -> dict:
        if task == "summarize_report":
            obs = data.get("observations") or []
            miss = data.get("missing_data") or []
            parts = [f"Проверенных наблюдений: {len(obs)}."]
            parts += [o if isinstance(o, str) else o.get("text", "") for o in obs[:6]]
            if miss:
                parts.append(f"Нет данных по {len(miss)} пунктам; выводы по ним не делались.")
            return {"text": " ".join(p for p in parts if p)}
        raise ProviderUnavailable(f"задача {task} не поддерживается")


class OllamaProvider:
    """Локальная открытая модель через Ollama-совместимый API (`POST /api/generate`).

    Только на ПК владельца и только по адресу обратной петли (127.0.0.1 / localhost / ::1); на production —
    никогда. Выключено по умолчанию: нужны CORP_LLM_ALLOWED=1, CORP_OLLAMA_URL и CORP_OLLAMA_MODEL. Модель
    получает только уже проверенный структурированный вход задачи из белого списка; торговый движок от неё не
    зависит — при любой ошибке `LimitedAI` берёт детерминированный результат."""
    name, kind = "ollama", "llm"
    LOOPBACK = ("127.0.0.1", "localhost", "::1")

    def __init__(self, url: str | None = None, model: str | None = None, *, opener=None, timeout_s: float = 60.0):
        self.url = url or os.environ.get("CORP_OLLAMA_URL", "")
        self.model = model or os.environ.get("CORP_OLLAMA_MODEL", "")
        self.timeout_s = timeout_s
        self._open = opener

    def _loopback(self) -> bool:
        from urllib.parse import urlparse
        try:
            u = urlparse(self.url)
        except ValueError:
            return False
        return u.scheme == "http" and u.hostname in self.LOOPBACK and not u.username and not u.password

    def available(self) -> bool:
        if os.environ.get("CORP_ENV", "").lower() == "production":
            return False
        return self._loopback() and bool(self.model) and os.environ.get("CORP_LLM_ALLOWED", "") == "1"

    def run(self, task: str, data: dict) -> dict:
        if not self.available():
            raise ProviderUnavailable("локальная модель не разрешена или не настроена")
        if task != "summarize_report":
            raise ProviderUnavailable(f"задача {task} не поддерживается локальной моделью")
        import json
        import urllib.request
        facts = "\n".join("- " + (o if isinstance(o, str) else str(o.get("text", "")))
                          for o in (data.get("observations") or [])[:20])
        miss = "\n".join("- " + str(m) for m in (data.get("missing_data") or [])[:20])
        prompt = ("Перескажи проверенные факты простым русским языком для владельца, 3–6 предложений. Не добавляй "
                  "новых фактов, прогнозов и рекомендаций, не используй призывов к сделкам. Если данных нет — так и "
                  f"скажи.\nФакты:\n{facts or '- нет'}\nНет данных:\n{miss or '- нет'}")
        body = json.dumps({"model": self.model, "prompt": prompt, "stream": False,
                           "options": {"temperature": 0.2, "num_predict": 400}}).encode()
        req = urllib.request.Request(self.url.rstrip("/") + "/api/generate", data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        opener = self._open or urllib.request.build_opener(urllib.request.ProxyHandler({})).open   # без прокси
        try:
            with opener(req, timeout=self.timeout_s) as r:
                out = json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001 — любая ошибка модели = откат на детерминированный результат
            raise ProviderUnavailable(f"локальная модель недоступна: {type(e).__name__}") from None
        text = str(out.get("response", "")).strip()
        if not text:
            raise ProviderUnavailable("пустой ответ модели")
        return {"text": text}


class RemoteProvider:
    name, kind = "remote", "llm"

    def available(self) -> bool:
        return False                                   # платные API запрещены бюджетом $0

    def run(self, task: str, data: dict) -> dict:
        raise ProviderUnavailable("внешние провайдеры не разрешены")


class LimitedAI:
    def __init__(self, providers=None):
        self.providers = providers or [DeterministicProvider()]
        self.fallback = DeterministicProvider()

    def run(self, task: str, data: dict, sources=()) -> dict:
        """`sources` — источники данных во входе. Лицензированные данные (Gemini, Chainlink) сторонний провайдер
        не получает, пока режим third_party_ai выключен (market_data/rights.py)."""
        from market_data import rights
        if task not in TASKS:
            raise ProviderUnavailable(f"задачи {task} нет в белом списке")
        spec = TASKS[task]
        clean = {k: data.get(k) for k in spec["input"]}
        for p in self.providers:
            if not p.available():
                continue
            if getattr(p, "third_party", p.name == "remote"):
                try:
                    rights.guard_third_party_ai(set(sources))
                except rights.ModeDenied:
                    continue
            try:
                out = p.run(task, clean)
            except ProviderUnavailable:
                continue
            if self._valid(out, spec):
                return {**out, "produced_by": p.name, "provider_kind": p.kind}
        out = self.fallback.run(task, clean)
        return {**out, "produced_by": self.fallback.name, "provider_kind": self.fallback.kind}

    @staticmethod
    def _valid(out: dict, spec: dict) -> bool:
        if not isinstance(out, dict) or set(out) - set(spec["output"]) or not all(k in out for k in spec["output"]):
            return False
        text = str(out.get("text", ""))
        return len(text) <= spec["max_chars"] and not any(w in text.lower() for w in FORBIDDEN)


def providers_status() -> list[dict]:
    return [{"name": p.name, "kind": p.kind, "available": p.available()}
            for p in (DeterministicProvider(), OllamaProvider(), RemoteProvider())]
