"""Чтение CSV исследований с явным определением формата (factor lab, Agent 6).

Один читатель для всех отделов, чтобы проверка была единообразной и «не прочитан» не терялся молча. Формат
определяется по заголовку (регистр и пробелы не важны, BOM допускается, разделитель `,` `;` `\\t` `|`):

| вид | столбцы | пример |
|---|---|---|
| ряд доходностей | дата + `ret`/`net_ret`/`return`/`r`/`net` [+ `gross_ret`, `turnover`] | `date,ret`; `date,gross_ret,net_ret,turnover` |
| ряд стоимости | дата + `nav`/`equity`/`wealth`/`price`/`close` | переводится в доходности (первая строка уходит) |
| матрица рядов | дата + ≥ 2 числовых столбцов без известных имён | `month,rep0,rep1,…` (случайные портфели) |
| сделки | `entry_t`/`entry_time` + `r`/`r_net` | читается `validation.read_csv` |
| панель | дата + `asset`/`symbol`/`ticker` + `value`/`ret` | `date,asset,value`, `date,asset,ret` |

Дата: `YYYY-MM-DD`, ISO-время (с зоной или без — считается UTC), `YYYY-MM` (месяц → последний день месяца),
`YYYYMMDD`, `DD.MM.YYYY`, секунды или миллисекунды эпохи. Доходности — доли (0.01 = 1 %); строки вида `1.5%`
переводятся в доли с пометкой; при `;` допускается десятичная запятая. Пустые/NaN значения пропускаются и
считаются; повтор даты, нераспознанная дата, текст вместо числа, доходность ≤ −100 % или «похожие на проценты»
значения — ошибка с понятным текстом (`FormatError`), а не тихий пропуск файла.
"""
from __future__ import annotations

import csv
import hashlib
import re
from pathlib import Path

import numpy as np
import pandas as pd

TIME_COLS = ("date", "day", "time", "t", "timestamp", "datetime", "month", "period", "ts", "as_of_date")
ASSET_COLS = ("asset", "symbol", "ticker", "cik", "permno", "instrument", "id")
RET_COLS = ("ret", "net_ret", "return", "returns", "net_return", "r", "net", "r_net")
GROSS_COLS = ("gross_ret", "gross", "gross_return", "r_gross")
NAV_COLS = ("nav", "equity", "wealth", "price", "close")
VALUE_COLS = ("value", "factor", "score", "x")
PIT_COLS = ("available_at", "known_at", "asof", "as_of")
TRADE_COLS = ("entry_t", "entry_time", "entry_ts", "signal_t")
NA = {"", "nan", "none", "null", "na", "n/a", "-", "#n/a"}

_MONTH = re.compile(r"^\d{4}[-/]\d{1,2}$")
_YMD8 = re.compile(r"^(19|20)\d{6}$")
_DMY = re.compile(r"^\d{1,2}\.\d{1,2}\.\d{4}$")
_NUM = re.compile(r"^-?\d+(\.\d+)?$")


class FormatError(ValueError):
    pass


def sha256_file(path, n: int = 16) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:n]


# ============================================================================================ таблица
def read_table(path) -> tuple[pd.DataFrame, str]:
    """CSV → таблица строк с нормализованными заголовками (нижний регистр, без пробелов). Возвращает и разделитель."""
    p = Path(path)
    with open(p, encoding="utf-8-sig", newline="") as f:
        head = f.readline()
    if not head.strip():
        raise FormatError(f"{p.name}: пустой файл или пустая первая строка")
    counts = {d: head.count(d) for d in (",", ";", "\t", "|")}
    sep = max(counts, key=counts.get)
    if counts[sep] == 0:
        raise FormatError(f"{p.name}: в заголовке один столбец ({head.strip()[:60]!r}) — нужен разделитель , ; или табуляция")
    try:
        df = pd.read_csv(p, sep=sep, dtype=str, keep_default_na=False, encoding="utf-8-sig", quoting=csv.QUOTE_MINIMAL)
    except Exception as e:                                       # повреждённый CSV
        raise FormatError(f"{p.name}: CSV не читается ({str(e)[:120]})") from None
    cols = [str(c).strip().lower() for c in df.columns]
    if len(set(cols)) != len(cols):
        raise FormatError(f"{p.name}: повторяющиеся имена столбцов {cols}")
    df.columns = cols
    if df.empty:
        raise FormatError(f"{p.name}: нет строк данных")
    return df, sep


def parse_dates(values: pd.Series, *, name: str = "") -> tuple[pd.DatetimeIndex, str]:
    """Строки дат → DatetimeIndex (UTC без зоны) и вид: day | month | epoch | iso. Ошибка — с номером строки."""
    s = values.astype(str).str.strip()
    if s.eq("").any():
        i = int(np.flatnonzero(s.eq("").to_numpy())[0])
        raise FormatError(f"{name}: пустая дата в строке {i + 2}")
    if s.str.match(_MONTH).all():
        per = pd.PeriodIndex(s.str.replace("/", "-", regex=False), freq="M")
        return pd.DatetimeIndex(per.to_timestamp(how="end").normalize()), "month"
    if s.str.match(_YMD8).all():
        return _guard(pd.to_datetime(s, format="%Y%m%d", errors="coerce"), s, name), "day"
    if s.str.match(_NUM).all():
        v = pd.to_numeric(s).astype("int64")
        unit = "ms" if (v.abs() > 10 ** 11).any() else "s"
        if (v < (3 * 10 ** 11 if unit == "ms" else 3 * 10 ** 8)).any():           # раньше 1979 — не время
            raise FormatError(f"{name}: числа в столбце даты не похожи на время эпохи (например {s.iloc[0]!r})")
        return pd.DatetimeIndex(pd.to_datetime(v, unit=unit)), "epoch"
    if s.str.match(_DMY).all():
        return _guard(pd.to_datetime(s, format="%d.%m.%Y", errors="coerce"), s, name), "day"
    d = pd.to_datetime(s, utc=True, format="ISO8601", errors="coerce")
    d = _guard(d, s, name)
    d = d.tz_localize(None) if getattr(d, "tz", None) is not None else d
    kind = "day" if (d == d.normalize()).all() else "iso"
    return d, kind


def _guard(d, s: pd.Series, name: str) -> pd.DatetimeIndex:
    d = pd.DatetimeIndex(d)
    bad = np.flatnonzero(d.isna())
    if len(bad):
        i = int(bad[0])
        raise FormatError(f"{name}: дата не распознана в строке {i + 2}: {s.iloc[i]!r} (нужно YYYY-MM-DD, YYYY-MM, "
                          "ISO-время или секунды эпохи)")
    return d


def parse_numbers(values: pd.Series, *, decimal_comma: bool = False, name: str = "") -> tuple[np.ndarray, int, bool]:
    """Строки → float; пустые/NaN → NaN (считаются). `1.5%` → 0.015. Текст вместо числа — ошибка со строкой."""
    s = values.astype(str).str.strip()
    na = s.str.lower().isin(NA)
    pct = s.str.endswith("%")
    t = s.str.rstrip("%")
    if decimal_comma:
        t = t.str.replace(",", ".", regex=False)
    x = pd.to_numeric(t.where(~na), errors="coerce")
    bad = np.flatnonzero((x.isna() & ~na).to_numpy())
    if len(bad):
        i = int(bad[0])
        raise FormatError(f"{name}: не число в строке {i + 2}: {s.iloc[i]!r}")
    arr = x.to_numpy(float)
    arr = np.where(pct.to_numpy(), arr / 100.0, arr)
    return arr, int(na.sum()), bool(pct.any())


def check_returns(r: np.ndarray, name: str) -> None:
    """Доходности — доли: ≤ −100 % невозможно; если больше 5 % значений по модулю > 1 — это проценты или цены."""
    v = r[np.isfinite(r)]
    if len(v) == 0:
        raise FormatError(f"{name}: нет ни одного числового значения доходности")
    if (v <= -1).any():
        raise FormatError(f"{name}: доходность ≤ −100 % ({v.min():.4g}) — похоже на проценты или цены, нужны доли "
                          "(0.01 = 1 %)")
    if np.mean(np.abs(v) > 1) > 0.05:
        raise FormatError(f"{name}: больше 5 % значений по модулю > 1 — похоже на проценты или уровни цены, "
                          "нужны доли (0.01 = 1 %)")


def _pick(cols, names):
    return next((c for c in names if c in cols), None)


def _time_col(df: pd.DataFrame, name: str) -> str:
    c = _pick(df.columns, TIME_COLS)
    if c:
        return c
    first = df.columns[0]
    try:
        parse_dates(df[first].head(20), name=name)
        return first
    except FormatError:
        raise FormatError(f"{name}: нет столбца даты (date/day/month/timestamp; столбцы: {list(df.columns)[:8]})") from None


# ============================================================================================ ряды
def read_series(path) -> dict:
    """Один CSV каталога рядов → {kind: series|matrix|trades|panel, …}. Для `panel` — только описание (ряды
    проверяются командой factor). Ошибка формата — `FormatError` с причиной."""
    p = Path(path)
    name = p.name
    df, sep = read_table(p)
    cols = list(df.columns)
    if _pick(cols, TRADE_COLS) and _pick(cols, ("r", "r_net", "net_r")):
        from strategy_lab import validation as V
        d = V.read_csv(p)
        d.update({"format": "сделки (entry_t, r)", "notes": []})
        return d
    tc = _time_col(df, name)
    if _pick(cols, ASSET_COLS):
        return {"kind": "panel", "format": f"панель ({tc}, {_pick(cols, ASSET_COLS)}, …)", "notes": [
            "панель дата × актив — проверяется командой factor, не как ряд"]}
    dc = sep == ";"
    dates, dkind = parse_dates(df[tc], name=name)
    notes = []
    rc, gc, nc = _pick(cols, RET_COLS), _pick(cols, GROSS_COLS), _pick(cols, NAV_COLS)
    out: dict = {"notes": notes, "date_kind": dkind}
    if rc or nc:
        if rc:
            net, skipped, pct = parse_numbers(df[rc], decimal_comma=dc, name=f"{name}:{rc}")
            fmt = f"ряд доходностей ({tc}, {rc}" + (f", {gc}" if gc else "") + (", turnover" if "turnover" in cols else "") + ")"
        else:
            lvl, skipped, pct = parse_numbers(df[nc], decimal_comma=dc, name=f"{name}:{nc}")
            if (lvl[np.isfinite(lvl)] <= 0).any():
                raise FormatError(f"{name}: столбец {nc} содержит значения ≤ 0 — это не уровень стоимости")
            net = np.full(len(lvl), np.nan)
            net[1:] = lvl[1:] / lvl[:-1] - 1
            fmt = f"ряд стоимости ({tc}, {nc}) → доходности"
            notes.append("стоимость переведена в доходности; первая строка — база")
        if pct:
            notes.append("значения с % переведены в доли")
        frame = pd.DataFrame({"net": net}, index=dates)
        if gc:
            frame["gross"] = parse_numbers(df[gc], decimal_comma=dc, name=f"{name}:{gc}")[0]
        if "turnover" in cols:
            frame["turnover"] = parse_numbers(df["turnover"], decimal_comma=dc, name=f"{name}:turnover")[0]
        frame = _dedupe_sort(frame, name, notes)
        keep = np.isfinite(frame["net"].to_numpy())
        dropped = int((~keep).sum())
        frame = frame[keep]
        if len(frame) < 3:
            raise FormatError(f"{name}: меньше 3 значений доходности")
        if dropped > 0.5 * (len(frame) + dropped):
            raise FormatError(f"{name}: больше половины строк без доходности ({dropped})")
        check_returns(frame["net"].to_numpy(), name)
        out.update({"kind": "series", "format": fmt, "dates": frame.index, "net": frame["net"].to_numpy(float),
                    "skipped": dropped})
        for k in ("gross", "turnover"):
            if k in frame and np.isfinite(frame[k].to_numpy()).all():
                out[k] = frame[k].to_numpy(float)
            elif k in frame:
                notes.append(f"{k}: есть пропуски — столбец не используется")
        return out
    num = [c for c in cols if c != tc]
    if not num:
        raise FormatError(f"{name}: кроме даты нет столбцов")
    mats = {}
    for c in num:
        try:
            mats[c] = parse_numbers(df[c], decimal_comma=dc, name=f"{name}:{c}")[0]
        except FormatError:
            raise FormatError(f"{name}: столбец {c!r} не числовой и не распознан (известные имена доходности: "
                              f"{', '.join(RET_COLS)}; стоимости: {', '.join(NAV_COLS)})") from None
    frame = _dedupe_sort(pd.DataFrame(mats, index=dates), name, notes)
    if len(num) == 1:
        check_returns(frame[num[0]].to_numpy(), name)
        notes.append(f"единственный числовой столбец {num[0]!r} принят за доходность")
        f1 = frame[np.isfinite(frame[num[0]].to_numpy())]
        return {"kind": "series", "format": f"ряд доходностей ({tc}, {num[0]})", "dates": f1.index,
                "net": f1[num[0]].to_numpy(float), "skipped": int(len(frame) - len(f1)), "notes": notes,
                "date_kind": dkind}
    check_returns(frame.to_numpy(float).ravel(), name)
    return {"kind": "matrix", "format": f"матрица рядов ({tc} + {len(num)} столбцов: {num[0]}…{num[-1]})",
            "dates": frame.index, "matrix": frame.to_numpy(float), "columns": num, "notes": notes,
            "date_kind": dkind}


def _dedupe_sort(frame: pd.DataFrame, name: str, notes: list) -> pd.DataFrame:
    if not frame.index.is_unique:
        dup = frame.index[frame.index.duplicated()][0]
        raise FormatError(f"{name}: повторяющаяся дата {dup.date()} — ряд должен иметь одну строку на дату")
    if not frame.index.is_monotonic_increasing:
        notes.append("строки отсортированы по дате")
        frame = frame.sort_index()
    return frame


def scan_series_dir(path) -> dict:
    """Все *.csv каталога (без подкаталогов): {loaded: {имя: ряд}, errors: {файл: причина}, formats, ignored}."""
    p = Path(path)
    if not p.is_dir():
        raise FormatError(f"{p}: каталог не найден")
    loaded, errors, formats = {}, {}, {}
    for f in sorted(p.iterdir()):
        if not f.is_file() or f.suffix.lower() != ".csv":
            continue
        try:
            d = read_series(f)
            formats[f.name] = d["format"] + (f" — {'; '.join(d['notes'])}" if d.get("notes") else "")
            if d["kind"] in ("series", "matrix"):
                d["file"] = f.name
                loaded[f.stem] = d
            else:
                errors[f.name] = f"не ряд: {d['format']}"
        except FormatError as e:
            errors[f.name] = str(e)
        except Exception as e:                                    # непредвиденное — тоже видно в отчёте
            errors[f.name] = f"ошибка чтения: {type(e).__name__}: {str(e)[:160]}"
    ignored = sorted(f.name for f in p.iterdir() if f.is_file() and f.suffix.lower() != ".csv")
    return {"dir": str(p), "loaded": loaded, "errors": errors, "formats": formats, "ignored": ignored}


# ============================================================================================ панели
def read_panel(path, *, role: str = "value") -> dict:
    """Панель факторa (`date,asset,value`) или доходностей (`date,asset,ret`), длинная или широкая (дата + столбцы
    активов). Возвращает {wide: DataFrame дата × актив, format, notes, pit_checked}.

    Точка во времени: если есть столбец `available_at`/`known_at`, каждая строка обязана иметь available_at ≤ date
    (иначе значение стало известно позже даты, к которой приписано, — заглядывание вперёд, `FormatError`)."""
    p = Path(path)
    name = p.name
    df, sep = read_table(p)
    cols = list(df.columns)
    tc = _time_col(df, name)
    ac = _pick(cols, ASSET_COLS)
    dc = sep == ";"
    notes = []
    vnames = RET_COLS if role == "ret" else VALUE_COLS
    if ac:
        vc = _pick(cols, vnames)
        if vc is None:
            others = [c for c in cols if c not in (tc, ac) and c not in PIT_COLS]
            if len(others) == 1:
                vc = others[0]
                notes.append(f"столбец значения {vc!r} принят по единственности")
            else:
                raise FormatError(f"{name}: не найден столбец значения ({'/'.join(vnames)}); столбцы {cols}")
        dates, _ = parse_dates(df[tc], name=name)
        vals, skipped, _ = parse_numbers(df[vc], decimal_comma=dc, name=f"{name}:{vc}")
        pit = _pick(cols, PIT_COLS)
        if pit:
            av, _ = parse_dates(df[pit], name=f"{name}:{pit}")
            late = np.asarray(av > dates)
            if late.any():
                i = int(np.flatnonzero(late)[0])
                raise FormatError(f"{name}: {int(late.sum())} строк с {pit} позже даты (первая — строка {i + 2}: "
                                  f"дата {dates[i].date()}, известно {av[i]}) — заглядывание вперёд")
        long = pd.DataFrame({"date": dates, "asset": df[ac].astype(str).str.strip().to_numpy(), "v": vals})
        long = long[np.isfinite(long["v"].to_numpy())]
        if long.duplicated(["date", "asset"]).any():
            r = long[long.duplicated(["date", "asset"])].iloc[0]
            raise FormatError(f"{name}: повтор пары (дата, актив): {r['date'].date()}, {r['asset']}")
        wide = long.pivot(index="date", columns="asset", values="v").sort_index()
        fmt = f"длинная панель ({tc}, {ac}, {vc})"
    else:
        dates, _ = parse_dates(df[tc], name=name)
        others = [c for c in cols if c != tc]
        if len(others) < 2:
            raise FormatError(f"{name}: нет столбца актива (asset/symbol/ticker) и меньше двух столбцов активов")
        wide = pd.DataFrame({c: parse_numbers(df[c], decimal_comma=dc, name=f"{name}:{c}")[0] for c in others},
                            index=dates)
        if not wide.index.is_unique:
            raise FormatError(f"{name}: повторяющаяся дата {wide.index[wide.index.duplicated()][0].date()}")
        wide = wide.sort_index()
        skipped = int(wide.isna().sum().sum())
        fmt = f"широкая панель ({tc} + {len(others)} активов)"
        pit = None
    wide.columns = [str(c) for c in wide.columns]
    wide.index.name = "date"
    if role == "ret":
        check_returns(wide.to_numpy(float).ravel(), name)
    if wide.shape[0] < 2 or wide.shape[1] < 2:
        raise FormatError(f"{name}: панель {wide.shape[0]}×{wide.shape[1]} — нужно ≥ 2 дат и ≥ 2 активов")
    return {"wide": wide.astype(float), "format": fmt, "notes": notes, "pit_checked": bool(pit), "skipped": skipped,
            "sha": sha256_file(p)}
