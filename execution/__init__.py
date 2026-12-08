"""Execution Engine — архитектура исполнения заявок (подготовка к будущей реальной торговле).

Состав: `OrderIntent` (намерение с детерминированным client_order_id) → `KillSwitch` → `RiskEngine` (до отправки)
→ `OrderManager` (журнал заявок SQLite, машина состояний, идемпотентность) → `VenueAdapter` → сверка позиций и
балансов, восстановление незавершённых заявок после перезапуска.

Подключена только виртуальная площадка (`PaperVenue`). Адаптера, отправляющего реальные заявки, в коде НЕТ:
`LiveVenueGate` отказывает всегда, а при `BROKER_MODE=live` сообщает, что для реальной площадки нужен отдельный
адаптер и решение владельца. Торговых ключей система не хранит и не запрашивает.
"""
from execution.engine import ExecutionEngine
from execution.killswitch import KillSwitch
from execution.models import Fill, OrderIntent, OrderState
from execution.oms import OrderManager
from execution.risk import RiskEngine, RiskLimits
from execution.venues import LiveVenueGate, PaperVenue, VenueAdapter

__all__ = ["ExecutionEngine", "KillSwitch", "OrderIntent", "OrderState", "Fill", "OrderManager", "RiskEngine",
           "RiskLimits", "PaperVenue", "LiveVenueGate", "VenueAdapter"]
