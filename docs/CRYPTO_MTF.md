# Crypto spot MTF — три гипотезы long-only (пакет `crypto_mtf`)

Ветка `trading/crypto-mtf` (от `trading/research-crypto-structure`). Ордеров, аккаунтов, ключей, плеча и деривативов
нет; бюджет $0. Определения: `strategy_lab/crypto_mtf_def.py`, SHA-256 определения
`b96cb99074b91e25689a532a7b85ba69c40c6ebaafdf940b0fc7375c064dc3c6`. Реализация: `strategy_lab/crypto_mtf.py`,
запуск: `scripts/research_crypto_mtf.py`, тесты причинности: `tests/test_crypto_mtf.py`.

## Часть 1. ПРЕДРЕГИСТРАЦИЯ (фиксируется до загрузки данных и до любого расчёта результатов)

**Параметры фиксированы.** Перебора нет, подстройки по результатам нет. Любое последующее исследование —
описательное и для решений не используется. Число испытаний в реестр: **3** (H1, H2, H3), запись
`Registry.record_trials('crypto_mtf', 3, …)` сразу после коммита предрегистрации.

### Данные

* Только Binance spot, публичный архив `data.binance.vision` (месячные zip свечей + `.CHECKSUM`, SHA-256 сверяется).
  Source Policy (`market_data/source_policy.py`, источник `binance`): approved, collect/store/research, рынок spot,
  хосты `data.binance.vision` и `data-api.binance.vision`. Фьючерсы, funding и OI не используются (запрещены).
* Вежливость: ≤ 2 запросов/с, повторы с экспоненциальной паузой; кэш вне git:
  `~/cp-private/research/crypto-mtf/cache`. Атрибуция: «Market data: Binance Vision (CC BY-NC-SA 4.0)».
* Символы: BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT, LINKUSDT. **Ограничение:** пары USDT — заместитель пар USD у Alpaca
  (базис USDT/USD, иная ликвидность и спред площадки исполнения).
* ТФ: загружаются 1h и 15m (15m — только для уточнения входа H1). 4h и 1d — агрегация 1h по UTC; описательная
  сверка с несколькими загруженными файлами 1d/4h.
* Загрузка 2018-05 … 2026-11 (разогрев индикаторов), SOL — с листинга 2020-08, LINK — с 2019-01. Сигнал допускается
  только при ≥ 200 барах D1 истории символа.

### Периоды

* IS = 2019-01-01 … 2022-12-31, OOS = 2023-01-01 … 2026-11-30; сделка относится к периоду по времени входа.
* **OOS-период уже ВИДЕН** в предыдущих крипто-исследованиях проекта (xinst2, mrpairs, pmom, cvol — D1 тех же
  монет); он не нетронутый. Единственная по-настоящему независимая проверка — будущая виртуальная торговля (Shadow).

### Издержки

База **0.30 % на сторону** (тейкер Alpaca crypto 0.25 % + 0.05 % полуспред/проскальзывание), стресс **0.60 %**.
pnl = exit − entry − c·(entry + exit); R = pnl / (entry − stop); % = pnl / entry. Издержки вычитаются из каждой сделки.

### Общие правила

Long-only, одна позиция на монету. Индикаторы — только по закрытым барам своего ТФ; значение старшего ТФ — только
после закрытия его бара. EMA(n): alpha = 2/(n+1), старт SMA(n); ATR14 — Уайлдер. Кандидаты строятся только по
данным и принимаются жадно по времени входа, если вход не раньше выхода предыдущей сделки этой монеты. Внутри бара:
стоп и цель задеты в одном баре → стоп. Гэп: бар открылся за стопом → исполнение по open; цель — по цене цели.
Открытая на конце данных сделка закрывается по последнему close.

### Гипотезы (дословно)

**H1 MTF trend pullback (Trend Following + Pullback).**
Regime: last closed D1 close > EMA50(D1) and EMA50(D1) higher than 10 D1 bars ago; last closed H4 close > EMA50(H4).
Pullback: within the last 6 closed H1 bars at least one H1 low ≤ EMA20(H1).
Trigger: an H1 close above the highest high of the 3 preceding H1 bars.
Entry refinement (M15): during the next 4 M15 bars, enter at the open of the M15 bar following the first M15 close
above the trigger H1 bar's high; if none, skip.
Stop: lowest low of the last 6 H1 bars − 0.2×ATR14(H1); skip if stop distance < 0.5 % or > 6 % of entry.
Exit: stop; or first H4 close below EMA20(H4) (exit at next H4 open); or 10 days max hold.

Уточнения (до данных): решение на закрытии H1-бара i; «последние 6 баров» = i−5…i (low сравнивается с EMA20 того же
бара); триггер close[i] > max(high[i−3…i−1]); окно M15 — 4 бара с open в [close(i), close(i)+60 мин); стоп =
min(low[i−5…i]) − 0.2·ATR14(H1)[i]; путь сделки — по M15; выход H4 — первый H4-бар с закрытием после входа и
close < EMA20(H4) → open следующего бара; удержание — выход по open первого M15-бара с open ≥ вход + 10 дней; цели нет.

**H2 Volatility compression → volume breakout → retest (Volatility Expansion + Volume Breakout + Breakout & Retest).**
Regime: last closed D1 close > EMA100(D1).
Compression: ATR14(H4)/close of the last closed H4 bar in the lowest 25 % of its previous 180 H4 values.
Breakout: an H4 close above the highest high of the previous 20 H4 bars, with that H4 volume > 1.5 × median volume of
the previous 50 H4 bars. Level L = that 20-bar high.
Retest entry (H1): within the next 12 H1 bars after the breakout H4 bar closes, an H1 bar whose low ≤ L + 0.3×ATR14(H1)
and whose close > L → enter at next H1 open. No retest → no trade (no chasing).
Stop: L − 1.0×ATR14(H4). Exit: target entry + 3R; or stop; or 7 days max hold (exit at that H1 close).

Уточнения: сжатие — состояние ДО пробоя: x = ATR14(H4)/close бара k−1 (последний закрытый перед пробойным баром k),
x ≤ 25 %-квантиля значений x[k−181…k−2]; режим D1 — на закрытии бара k; ретест — первый из 12 H1-баров с open ≥
close(k), ATR14(H1) — того же H1-бара; стоп = L − ATR14(H4)[k], вход ≤ стопа → пропуск; путь — по H1; удержание —
выход по close первого H1-бара с закрытием ≥ вход + 7 дней.

**H3 False breakdown / liquidity sweep & reclaim in uptrend (False Breakout + Market Structure).**
Regime: last closed D1 close > EMA50(D1).
Level: the lowest low of the previous 3 completed UTC days.
Sweep: an H1 bar with low < level − 0.2×ATR14(H1) and close > level, and its volume ≥ median volume of the previous
50 H1 bars.
Entry: next H1 open. Stop: that sweep bar's low − 0.1×ATR14(H1). Exit: target 2R; or stop; or 48 H1 bars max.

Уточнения: уровень — min(low) суточных баров d−3, d−2, d−1 для бара в сутках d; путь — по H1; удержание — выход по
close 48-го H1-бара, считая бар входа.

### Метрики

По гипотезе, IS и OOS отдельно, база и стресс: сделки, win rate, PF, ожидание (R и %), сумма R, MaxDD (R), среднее
удержание, экспозиция %; по монетам; по годам; 95 % ДИ ожидания R — стационарный блочный бутстреп с кластерами
«день входа» (`strategy_lab/validation.validate_trades`, 2000 повторов); DSR при N = все испытания реестра
(`Registry.total_trials()`, после записи пакета).

**Плацебо / контроль беты.** Для каждой реальной сделки — случайный вход (open часового бара) той же монеты в том же
периоде среди часов, где выполнен режим гипотезы (H1: D1+H4; H2: D1 > EMA100; H3: D1 > EMA50), удержание ровно как
у реальной сделки, выход по времени, те же издержки; 500 повторов (seed 20261209); статистика — среднее чистое % на
сделку; перцентиль = доля повторов строго ниже реального. Плюс buy-and-hold в часы режима (описательно, без
издержек): дрейф на «сделку» средней длины и суммарная доходность в режиме.

Описательно (не для решения): по монетам, годам, режиму BTC (D1 close > EMA200 при входе), причине выхода.

### Правило решения (по каждой гипотезе)

«Кандидат для виртуальной торговли (Shadow)» — только если **все**: OOS-ожидание > 0 при базе; > 0 при стрессе;
реальное OOS-ожидание (среднее чистое %, база) выше ≥ 95 % повторов плацебо; OOS-ожидание (R, база) > 0 минимум на
3 из 5 монет; ≥ 40 OOS-сделок (база). Иначе — «rejected»; «inconclusive», если OOS-сделок < 40. IS никогда не
отменяет OOS.

### Тесты причинности (unittest, без сети, синтетические данные)

Усечение будущих баров не меняет прошлых решений; значения старшего ТФ — только после закрытия бара; применение
издержек; консервативное правило «стоп и цель в одном баре → стоп»; гэп за стопом → open.

### Примечание к данным (добавлено до прогона, вместе с реализацией)

* Данные — месячные zip `data.binance.vision` (1h и 15m для всех пяти монет, SHA-256 по `.CHECKSUM`), с 2018-05
  (разогрев). Локальная база проекта `data/market_data.db` (REST data-api.binance.vision, с 2019-01-01, 15m только
  BTC/ETH/SOL) для расчёта не используется — только для описательной сверки в `--dry-run` (режим только чтения).
  Запасной вариант «вход H1 по open часа без M15» не нужен: 15m загружены для всех монет.
* Аудит причинности (`causality_audit`) на реальных данных перед прогоном: для случайных моментов усечения значения
  D1/H4 и режимы на всех закрытых часах, а также все кандидаты со входом раньше усечения − 1 ч совпадают с полными
  данными; тест `test_audit_detects_lookahead` проверяет, что аудит ловит использование незакрытого бара старшего ТФ.
