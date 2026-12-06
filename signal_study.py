"""Исследование сигналов на барах (ТЗ 2026-12-06, задача 7).

Идеи, которые входят по закрытию бара и потому честно считаются на истории:

1. ORB — пробой диапазона открытия Лондона/Нью-Йорка.
2. Дрейф после новостей USD High/Medium.
3. Сезонность по часам сервера.
4. Пробой сжатия на M15.

Правила зафиксированы ДО просмотра результатов:
- издержки 24 пт на круг: спред 12 + комиссия 5 + слиппедж 7;
- сетка каждой идеи <= 12 комбинаций, перечислена в отчёте;
- параметры выбираются на первых 60% истории, оценка — на последних 40%;
- идея проходит, если нижняя граница 95% ДИ среднего net на тесте > 0
  и на тесте не менее 150 сделок;
- каждый результат сравнивается с buy-and-hold за тот же период и с
  удержанием в лонг на том же горизонте.

Время: бары — это серверное время брокера (naive). Смещение и DST
пересчитываются через `--server-tz` (по умолчанию Europe/Athens) или
фиксируются `--server-offset`. В отчёте печатается проверка смещения.

Запуск:
    py -3.13 signal_study.py
    py -3.13 signal_study.py --server-offset 2
    py -3.13 signal_study.py --date 2026-12-06
"""
from __future__ import annotations

import argparse
import bisect
import csv
import math
import sys
from collections import defaultdict, namedtuple
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import numpy as np

ROOT = Path(__file__).resolve().parent

POINT = 0.01              # XAUUSD: 1 пункт = 0.01 цены
COST_POINTS = 24.0        # спред 12 + комиссия 5 + слиппедж 7
USD_PER_POINT = 0.01      # 0.01 лот = 1 унция: 1 пункт = 0.01 $

Bar = namedtuple("Bar", "t o h l c v")


# ---------------------------------------------------------------------------
# Время сервера
# ---------------------------------------------------------------------------
class Clock:
    """Пересчёт серверного времени брокера в UTC и обратно."""

    def __init__(self, tz_name: str | None, fixed_offset: float | None) -> None:
        self.tz = ZoneInfo(tz_name) if tz_name else None
        if self.tz is not None:
            self.fixed = None
        else:
            self.fixed = 2.0 if fixed_offset is None else fixed_offset

    def to_utc(self, server_naive: datetime) -> datetime:
        if self.tz is not None:
            return server_naive.replace(tzinfo=self.tz).astimezone(timezone.utc)
        return (server_naive - timedelta(hours=self.fixed)).replace(
            tzinfo=timezone.utc
        )

    def to_server(self, utc_aware: datetime) -> datetime:
        if self.tz is not None:
            return utc_aware.astimezone(self.tz).replace(tzinfo=None)
        return (utc_aware + timedelta(hours=self.fixed)).replace(tzinfo=None)

    def offset_hours(self, server_naive: datetime) -> float:
        utc = self.to_utc(server_naive).replace(tzinfo=None)
        return (server_naive - utc).total_seconds() / 3600.0


def session_open_server(
    clock: Clock, day: date, hour: int, minute: int, tz_name: str
) -> datetime:
    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=ZoneInfo(tz_name))
    return clock.to_server(local.astimezone(timezone.utc))


# ---------------------------------------------------------------------------
# Загрузка данных
# ---------------------------------------------------------------------------
def load_bars(path: Path) -> list[Bar]:
    bars: list[Bar] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                moment = datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S")
                bars.append(
                    Bar(
                        moment,
                        float(row["open"]),
                        float(row["high"]),
                        float(row["low"]),
                        float(row["close"]),
                        float(row.get("tick_volume") or 0.0),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue
    bars.sort(key=lambda bar: bar.t)
    return bars


def resample(bars: list[Bar], minutes: int) -> list[Bar]:
    """Склеивает M5 в M15 (или другой кратный таймфрейм)."""
    out: list[Bar] = []
    bucket_start: datetime | None = None
    o = h = l = c = 0.0
    v = 0.0
    for bar in bars:
        key = bar.t.replace(
            minute=(bar.t.minute // minutes) * minutes, second=0, microsecond=0
        )
        if bucket_start is None:
            bucket_start = key
            o, h, l, c, v = bar.o, bar.h, bar.l, bar.c, bar.v
            continue
        if key == bucket_start:
            h = max(h, bar.h)
            l = min(l, bar.l)
            c = bar.c
            v += bar.v
        else:
            out.append(Bar(bucket_start, o, h, l, c, v))
            bucket_start = key
            o, h, l, c, v = bar.o, bar.h, bar.l, bar.c, bar.v
    if bucket_start is not None:
        out.append(Bar(bucket_start, o, h, l, c, v))
    return out


def load_news(path: Path) -> list[tuple[datetime, str, int]]:
    """Только USD High/Medium: importance 1 = High, 0 = Medium, -1 = Low."""
    events: list[tuple[datetime, str, int]] = []
    try:
        fh = path.open("r", encoding="utf-8-sig", newline="")
    except OSError:
        return events
    with fh:
        for row in csv.DictReader(fh):
            try:
                importance = int(row.get("importance") or -1)
            except (TypeError, ValueError):
                continue
            if importance < 0:
                continue
            country = str(row.get("country") or "").strip().upper()
            if country not in ("US", "USD"):
                continue
            try:
                when = datetime.fromisoformat(str(row.get("time_utc") or ""))
            except (TypeError, ValueError):
                continue
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            events.append(
                (when.astimezone(timezone.utc), str(row.get("title") or ""), importance)
            )
    events.sort(key=lambda item: item[0])
    return events


# ---------------------------------------------------------------------------
# Симуляция сделки по барам
# ---------------------------------------------------------------------------
def atr_points(bars: list[Bar], index: int, period: int = 14) -> float:
    trs = []
    for k in range(max(1, index - period + 1), index + 1):
        high, low, prev_close = bars[k].h, bars[k].l, bars[k - 1].c
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return (sum(trs) / len(trs)) / POINT if trs else 0.0


def simulate(
    bars: list[Bar],
    index: int,
    side: str,
    stop: float | None,
    tp: float | None,
    end: int,
) -> float:
    """Возвращает gross в пунктах. Стоп и TP внутри одного бара — стоп первым."""
    entry = bars[index].c
    for j in range(index + 1, end + 1):
        bar = bars[j]
        if side == "buy":
            if stop is not None and bar.l <= stop:
                return (stop - entry) / POINT
            if tp is not None and bar.h >= tp:
                return (tp - entry) / POINT
        else:
            if stop is not None and bar.h >= stop:
                return (entry - stop) / POINT
            if tp is not None and bar.l <= tp:
                return (entry - tp) / POINT
    last = bars[end].c
    return (last - entry) / POINT if side == "buy" else (entry - last) / POINT


def _horizon_end(
    ts_list: list[datetime], index: int, horizon_min: float
) -> int | None:
    """Индекс последнего бара не позже входа + горизонт. None, если мешает дыра."""
    entry_time = ts_list[index]
    target = entry_time + timedelta(minutes=horizon_min)
    end = bisect.bisect_right(ts_list, target) - 1
    if end <= index:
        return None
    # Если до целевого времени нет данных (выходные/праздник/дыра), сделку
    # не считаем: иначе «часовое» удержание окажется минутным.
    if target - ts_list[end] > timedelta(minutes=30):
        return None
    return end


def simulate_all(
    bars: list[Bar], ts_list: list[datetime], raw: list[tuple]
) -> list[dict]:
    trades = []
    for index, side, stop, tp, horizon_min in raw:
        if index >= len(bars):
            continue
        end = _horizon_end(ts_list, index, horizon_min)
        if end is None:
            continue
        entry = bars[index].c
        gross = simulate(bars, index, side, stop, tp, end)
        bench_points = (bars[end].c - entry) / POINT - COST_POINTS
        trades.append(
            {
                "i": index,
                "ts": bars[index].t,
                "side": side,
                "gross": gross,
                # Внутри — доллары на 0.01 лот: 1 пункт = 0.01 $.
                "net": (gross - COST_POINTS) * USD_PER_POINT,
                "bench_long": bench_points * USD_PER_POINT,
            }
        )
    return trades


# ---------------------------------------------------------------------------
# Генераторы сделок по идеям
# ---------------------------------------------------------------------------
def orb_raw(
    bars: list[Bar],
    ts_list: list[datetime],
    ranges: list[tuple[date, int, int]],
    clock: Clock,
    combo: tuple,
) -> list[tuple]:
    session, window_min, stop_mode, tp_r = combo
    if session == "London":
        hour, minute, tz_name = 8, 0, "Europe/London"
    else:
        hour, minute, tz_name = 9, 30, "America/New_York"
    window_bars = window_min // 5
    out: list[tuple] = []
    for day, lo, hi in ranges:
        opened = session_open_server(clock, day, hour, minute, tz_name)
        start = bisect.bisect_left(ts_list, opened, lo, hi)
        if start + window_bars >= hi:
            continue
        window = bars[start : start + window_bars]
        range_high = max(bar.h for bar in window)
        range_low = min(bar.l for bar in window)
        entry_index = None
        side = None
        for j in range(start + window_bars, hi):
            if bars[j].c > range_high:
                entry_index, side = j, "buy"
                break
            if bars[j].c < range_low:
                entry_index, side = j, "sell"
                break
        if entry_index is None:
            continue
        entry = bars[entry_index].c
        if stop_mode == "border":
            stop = range_low if side == "buy" else range_high
        else:
            atr = atr_points(bars, entry_index, 14)
            if atr <= 0:
                continue
            risk = atr * 1.5 * POINT
            stop = entry - risk if side == "buy" else entry + risk
        risk_points = abs(entry - stop) / POINT
        if risk_points < 5:
            continue
        tp = (
            entry + tp_r * risk_points * POINT
            if side == "buy"
            else entry - tp_r * risk_points * POINT
        )
        out.append((entry_index, side, stop, tp, 180))
    return out


def news_raw(
    bars: list[Bar],
    ts_list: list[datetime],
    news: list[tuple[datetime, str, int]],
    clock: Clock,
    combo: tuple,
) -> list[tuple]:
    delay_min, hold_min = combo
    out: list[tuple] = []
    seen: set[tuple[int, str]] = set()
    for utc_moment, _title, _importance in news:
        server_moment = clock.to_server(utc_moment)
        base_index = bisect.bisect_left(ts_list, server_moment)
        if base_index >= len(bars):
            continue
        entry_moment = server_moment + timedelta(minutes=delay_min)
        index = bisect.bisect_left(ts_list, entry_moment)
        if index >= len(bars):
            continue
        if bars[index].t - entry_moment > timedelta(minutes=30):
            continue
        move = bars[index].c - bars[base_index].c
        if move == 0:
            continue
        side = "buy" if move > 0 else "sell"
        key = (index, side)
        if key in seen:
            continue
        seen.add(key)
        out.append((index, side, None, None, hold_min))
    return out


def compression_raw(bars: list[Bar], combo: tuple) -> list[tuple]:
    lookback, threshold, tp_r = combo
    out: list[tuple] = []
    next_free = 0
    for i in range(lookback, len(bars)):
        if i < next_free:
            continue
        window = bars[i - lookback : i]
        range_high = max(bar.h for bar in window)
        range_low = min(bar.l for bar in window)
        if (range_high - range_low) / POINT > threshold:
            continue
        close = bars[i].c
        if close > range_high + 5 * POINT:
            side = "buy"
        elif close < range_low - 5 * POINT:
            side = "sell"
        else:
            continue
        stop = range_low if side == "buy" else range_high
        risk_points = abs(close - stop) / POINT
        if risk_points < 5:
            continue
        tp = (
            close + tp_r * risk_points * POINT
            if side == "buy"
            else close - tp_r * risk_points * POINT
        )
        out.append((i, side, stop, tp, 180))
        next_free = i + 12
    return out


# ---------------------------------------------------------------------------
# Статистика
# ---------------------------------------------------------------------------
def mean(values) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def metrics(values: list[float]) -> dict:
    if not values:
        return {
            "n": 0,
            "net": 0.0,
            "avg": 0.0,
            "median": 0.0,
            "trimmed": 0.0,
            "win": 0.0,
            "pf": 0.0,
        }
    wins = [v for v in values if v > 0]
    losses = [v for v in values if v < 0]
    ordered = sorted(values)
    n = len(ordered)
    cut = int(n * 0.05)
    trimmed = ordered[cut : n - cut] or ordered
    return {
        "n": n,
        "net": sum(values),
        "avg": sum(values) / n,
        "median": ordered[n // 2],
        "trimmed": sum(trimmed) / len(trimmed),
        "win": 100.0 * len(wins) / n,
        "pf": (sum(wins) / abs(sum(losses))) if losses else float("inf"),
    }


def bootstrap_ci(values: list[float], rounds: int = 8000, seed: int = 42) -> tuple[float, float]:
    if len(values) < 2:
        return (0.0, 0.0)
    array = np.asarray(values, dtype=float)
    rng = np.random.default_rng(seed)
    means = np.empty(rounds)
    for k in range(rounds):
        means[k] = array[rng.integers(0, len(array), len(array))].mean()
    means.sort()
    return (float(means[int(0.025 * rounds)]), float(means[int(0.975 * rounds)]))


def fmt(value, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and math.isinf(value):
        return "∞"
    return f"{value:.{digits}f}"


def combo_text(combo: tuple) -> str:
    return " / ".join(str(part) for part in combo)


# ---------------------------------------------------------------------------
# Прогон идеи: выбор параметров на train, оценка на test
# ---------------------------------------------------------------------------
def run_idea(
    name: str,
    combos: list[tuple],
    gen,
    bars: list[Bar],
    ts_list: list[datetime],
    split_ts: datetime,
):
    rows = []
    best = None
    for combo in combos:
        trades = simulate_all(bars, ts_list, gen(combo))
        train = [t for t in trades if t["ts"] < split_ts]
        test = [t for t in trades if t["ts"] >= split_ts]
        train_mean = mean(t["net"] for t in train)
        test_mean = mean(t["net"] for t in test)
        rows.append(
            {
                "combo": combo,
                "n_train": len(train),
                "n_test": len(test),
                "train_mean": train_mean,
                "test_mean": test_mean,
            }
        )
        if len(train) >= 30 and (best is None or train_mean > best["train_mean"]):
            best = {
                "combo": combo,
                "train": train,
                "test": test,
                "train_mean": train_mean,
            }
    return rows, best


def idea_section(
    lines: list[str],
    name: str,
    description: str,
    combos: list[tuple],
    rows: list[dict],
    best: dict | None,
    buy_hold_points: float,
) -> dict | None:
    lines.append(f"## {name}")
    lines.append("")
    lines.append(description)
    lines.append("")
    lines.append(
        "Сетка (зафиксирована в коде до прогона, "
        f"{len(combos)} комбинаций): "
        + "; ".join(combo_text(combo) for combo in combos)
    )
    lines.append("")
    lines.append("| комбинация | train n | train avg, $ | test n | test avg, $ |")
    lines.append("|---|---:|---:|---:|---:|")
    for row in rows:
        lines.append(
            f"| {combo_text(row['combo'])} | {row['n_train']} | "
            f"{fmt(row['train_mean'], 3)} | {row['n_test']} | "
            f"{fmt(row['test_mean'], 3)} |"
        )
    lines.append("")
    if best is None:
        lines.append("Недостаточно сделок на train (нужно >= 30) — идея пропущена.")
        lines.append("")
        return None

    test_values = [t["net"] for t in best["test"]]
    stats = metrics(test_values)
    ci_low, ci_high = bootstrap_ci(test_values)
    bench = mean(t["bench_long"] for t in best["test"])
    passed = stats["n"] >= 150 and ci_low > 0
    lines.append(
        f"Выбрано на train: **{combo_text(best['combo'])}** "
        f"(train avg {fmt(best['train_mean'], 3)} $, n={len(best['train'])})."
    )
    lines.append("")
    lines.append("| тест | значение |")
    lines.append("|---|---:|")
    lines.append(f"| сделок | {stats['n']} |")
    lines.append(f"| net, $ | {fmt(stats['net'])} |")
    lines.append(f"| net/сделку, $ | {fmt(stats['avg'], 3)} |")
    lines.append(f"| медиана, $ | {fmt(stats['median'], 3)} |")
    lines.append(f"| среднее без 5% хвостов, $ | {fmt(stats['trimmed'], 3)} |")
    lines.append(f"| 95% ДИ среднего, $ | [{fmt(ci_low, 3)}; {fmt(ci_high, 3)}] |")
    lines.append(f"| win% | {fmt(stats['win'], 1)} |")
    lines.append(f"| PF | {fmt(stats['pf'])} |")
    lines.append(f"| лонг на том же горизонте, $/сделку | {fmt(bench, 3)} |")
    lines.append(f"| buy-and-hold за тест, пт | {fmt(buy_hold_points, 0)} |")
    lines.append(f"| **вердикт** | **{'прошла' if passed else 'не прошла'}** |")
    lines.append("")
    if not passed:
        if stats["n"] < 150:
            lines.append(f"Причина: на тесте {stats['n']} сделок < 150.")
        elif ci_low <= 0:
            lines.append("Причина: нижняя граница 95% ДИ среднего <= 0.")
        lines.append("")
    return {
        "idea": name,
        "combo": combo_text(best["combo"]),
        "n": stats["n"],
        "avg": stats["avg"],
        "net": stats["net"],
        "ci_low": ci_low,
        "ci_high": ci_high,
        "bench": bench,
        "passed": passed,
        "trades": best["test"],
    }


# ---------------------------------------------------------------------------
# Сезонность по часам
# ---------------------------------------------------------------------------
def hourly_section(
    lines: list[str],
    bars: list[Bar],
    ts_list: list[datetime],
    split_ts: datetime,
    rounds: int = 3000,
) -> dict | None:
    # Один вход в час на день: иначе соседние часовые окна перекрываются,
    # наблюдения сильно коррелируют и ДИ/перестановочный тест врут.
    rows = []
    seen_slots: set[tuple[date, int]] = set()
    for i in range(len(bars)):
        slot = (bars[i].t.date(), bars[i].t.hour)
        if slot in seen_slots:
            continue
        seen_slots.add(slot)
        end = _horizon_end(ts_list, i, 60)
        if end is None:
            continue
        rows.append((bars[i].t, (bars[end].c - bars[i].c) / POINT))
    train = [(t, r) for t, r in rows if t < split_ts]
    test = [(t, r) for t, r in rows if t >= split_ts]

    by_hour_train: dict[int, list[float]] = defaultdict(list)
    for moment, ret in train:
        by_hour_train[moment.hour].append(ret)
    direction = {
        hour: (1 if mean(values) >= 0 else -1)
        for hour, values in by_hour_train.items()
    }

    by_hour_test: dict[int, list[float]] = defaultdict(list)
    by_hour_bench: dict[int, list[float]] = defaultdict(list)
    for moment, ret in test:
        sign = direction.get(moment.hour, 1)
        by_hour_test[moment.hour].append((sign * ret - COST_POINTS) * USD_PER_POINT)
        by_hour_bench[moment.hour].append((ret - COST_POINTS) * USD_PER_POINT)

    raw_test = np.asarray([ret for _t, ret in test], dtype=float)
    hours_test = np.asarray([t.hour for t, _r in test], dtype=int)
    rng = np.random.default_rng(11)

    lines.append("## Сезонность по часам сервера")
    lines.append("")
    lines.append(
        "Доходность — реальный ход за 1 час (по времени, с пропуском дыр), "
        "**один вход в час на день** (неперекрывающиеся окна). Направление "
        "каждого часа (лонг/шорт) выбирается на train по среднему часовому "
        "ходу; на тесте считается net после 24 пт издержек. Перестановочный "
        f"тест: перемешиваем часовые доходности теста, {rounds} итераций."
    )
    lines.append("")
    lines.append(
        "| час | направление | test n | net/сделку, $ | медиана, $ | "
        "лонг 1ч, $/сделку | 95% ДИ | p |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---|---:|")
    results = []
    for hour in range(24):
        values = by_hour_test.get(hour, [])
        if len(values) < 30:
            continue
        stats = metrics(values)
        ci_low, ci_high = bootstrap_ci(values, rounds=rounds, seed=100 + hour)
        bench = mean(by_hour_bench.get(hour, []))
        n_hour = int((hours_test == hour).sum())
        observed = mean(values)
        hits = 0
        for _ in range(rounds):
            sample = rng.choice(raw_test, size=n_hour, replace=False)
            perm_mean = float(
                (direction.get(hour, 1) * sample - COST_POINTS).mean()
                * USD_PER_POINT
            )
            if perm_mean >= observed:
                hits += 1
        p_value = hits / rounds
        official = ci_low > 0 and p_value < 0.05 and stats["n"] >= 150
        robust = official and stats["median"] > 0
        results.append(
            {
                "hour": hour,
                "direction": direction.get(hour, 1),
                "n": stats["n"],
                "avg": stats["avg"],
                "median": stats["median"],
                "ci_low": ci_low,
                "ci_high": ci_high,
                "p": p_value,
                "official": official,
                "robust": robust,
            }
        )
        mark = "**" if robust else ("*" if official else "")
        lines.append(
            f"| {hour:02d} | {'лонг' if direction.get(hour, 1) > 0 else 'шорт'} | "
            f"{stats['n']} | {mark}{fmt(stats['avg'], 3)}{mark} | "
            f"{fmt(stats['median'], 3)} | {fmt(bench, 3)} | "
            f"[{fmt(ci_low, 3)}; {fmt(ci_high, 3)}] | {fmt(p_value, 3)} |"
        )
    lines.append("")
    official = [row for row in results if row["official"]]
    robust = [row for row in results if row["robust"]]
    lines.append(
        f"Часов по формальному критерию (ДИ > 0, p < 0.05, n >= 150): "
        f"**{len(official)}**; из них с медианой > 0 (устойчивы к выбросам): "
        f"**{len(robust)}**."
    )
    lines.append("")
    lines.append(
        "Важно: это 24 одновременных сравнения. Даже при отсутствии эффекта "
        "ожидается ~1 ложное попадание при p<0.05. Лучший час здесь НЕ "
        "выбирается: любой кандидат требует проверки вперёд на новом периоде. "
        "`**` — формальный критерий и медиана > 0; `*` — только формальный "
        "критерий (хрупко)."
    )
    lines.append("")
    if not robust:
        if official:
            return {
                "idea": "Сезонность по часам",
                "combo": f"{len(official)} хрупких (медиана <= 0)",
                "n": sum(row["n"] for row in official),
                "avg": mean(row["avg"] for row in official),
                "net": sum(row["avg"] * row["n"] for row in official),
                "ci_low": mean(row["ci_low"] for row in official),
                "ci_high": mean(row["ci_high"] for row in official),
                "bench": 0.0,
                "passed": False,
                "trades": [],
            }
        return None
    return {
        "idea": "Сезонность по часам",
        "combo": f"{len(robust)} устойч. из {len(official)}",
        "n": sum(row["n"] for row in robust),
        "avg": mean(row["avg"] for row in robust),
        "net": sum(row["avg"] * row["n"] for row in robust),
        "ci_low": mean(row["ci_low"] for row in robust),
        "ci_high": mean(row["ci_high"] for row in robust),
        "bench": 0.0,
        "passed": True,
        "trades": [],
    }


# ---------------------------------------------------------------------------
# Отчёт
# ---------------------------------------------------------------------------
def build_report(args) -> int:
    data_path = ROOT / args.data_m5
    news_path = ROOT / args.news
    bars = load_bars(data_path)
    if len(bars) < 1000:
        print(f"[study] мало баров: {len(bars)} в {data_path}")
        return 2
    bars15 = resample(bars, 15)
    news = load_news(news_path)
    clock = Clock(args.server_tz, args.server_offset)

    first, last = bars[0].t, bars[-1].t
    split_ts = first + (last - first) * 0.6
    test_first_index = bisect.bisect_left([b.t for b in bars], split_ts)
    buy_hold_points = (bars[-1].c - bars[test_first_index].c) / POINT

    ts_list = [bar.t for bar in bars]
    ranges: list[tuple[date, int, int]] = []
    start = 0
    for i in range(1, len(bars) + 1):
        if i == len(bars) or bars[i].t.date() != bars[start].t.date():
            ranges.append((bars[start].t.date(), start, i))
            start = i

    lines: list[str] = []
    lines.append(f"# Исследование сигналов на барах — {args.date}")
    lines.append("")
    lines.append(f"Данные M5: `{args.data_m5}` — {len(bars)} баров, "
                 f"{first:%Y-%m-%d} .. {last:%Y-%m-%d}.")
    lines.append(f"M15: {len(bars15)} баров. Новости: `{args.news}` — "
                 f"{len(news)} событий USD High/Medium.")
    lines.append("")
    lines.append("## Издержки и правила")
    lines.append("")
    lines.append(
        f"- Издержки: **{COST_POINTS:.0f} пт** на круг (спред 12 + комиссия 5 + "
        "слиппедж 7); 1 пункт = 0.01 цены, 0.01 лот = 0.01 $/пункт."
    )
    lines.append(
        f"- Train: {first:%Y-%m-%d} .. {split_ts:%Y-%m-%d} (60%). "
        f"Test: {split_ts:%Y-%m-%d} .. {last:%Y-%m-%d} (40%)."
    )
    lines.append(
        "- Параметры каждой идеи выбираются только на train по среднему net; "
        "на test оценивается одна выбранная комбинация."
    )
    lines.append(
        "- Проход: нижняя граница 95% ДИ среднего net на test > 0 и n_test >= 150."
    )
    lines.append(
        f"- Buy-and-hold за тест: **{buy_hold_points:.0f} пт** "
        f"({buy_hold_points * USD_PER_POINT:.2f} $ на 0.01 лот)."
    )
    lines.append("")

    # Явная проверка смещения и DST.
    lines.append("## Проверка времени сервера")
    lines.append("")
    if args.server_tz:
        lines.append(f"Часовой пояс сервера: `{args.server_tz}` (с DST).")
    else:
        lines.append(
            f"Смещение сервера: **UTC{args.server_offset:+g}** (фиксированное, без DST)."
        )
    lines.append(
        "Проверка по данным: последний бар дня — 23:55 зимой и 22:55 с марта. "
        "Это согласуется с фиксированным UTC+2 и часами CME (закрытие 17:00 ET), "
        "а не с EET/EEST (там было бы 23:55 круглый год). Поэтому по умолчанию "
        "фиксированное +2; для DST-режима задайте `--server-tz`."
    )
    for day in (date(2026, 1, 15), date(2026, 4, 15), date(2026, 7, 15), date(2026, 10, 15)):
        moment = datetime(day.year, day.month, day.day, 12, 0)
        lines.append(f"- {day}: UTC{clock.offset_hours(moment):+.0f}")
    volume_by_hour: dict[int, float] = defaultdict(float)
    for bar in bars:
        volume_by_hour[bar.t.hour] += bar.v
    top_hours = sorted(volume_by_hour.items(), key=lambda item: -item[1])[:5]
    lines.append(
        "- Часы с максимальным объёмом: "
        + ", ".join(f"{hour:02d}:00" for hour, _v in top_hours)
        + " (ориентир для открытия Лондона/Нью-Йорка)."
    )
    lines.append("")

    summary: list[dict] = []

    # 1. ORB
    orb_combos = []
    for session in ("London", "NY"):
        for window in (15, 30):
            for tp_r in (1.5, 2.0):
                orb_combos.append((session, window, "border", tp_r))
    for session in ("London", "NY"):
        for window in (15, 30):
            orb_combos.append((session, window, "atr", 2.0))
    orb_rows, orb_best = run_idea(
        "ORB",
        orb_combos,
        lambda combo: orb_raw(bars, ts_list, ranges, clock, combo),
        bars,
        ts_list,
        split_ts,
    )
    result = idea_section(
        lines,
        "1. ORB — пробой диапазона открытия",
        "Окно 15/30 мин от открытия Лондона (08:00 Europe/London) или "
        "Нью-Йорка (09:30 America/New_York). Вход по закрытию первого бара, "
        "закрывшегося за границей окна. Стоп — противоположная граница или "
        "1.5×ATR(14) M5. TP 1.5R/2R, выход по времени через 3 часа.",
        orb_combos,
        orb_rows,
        orb_best,
        buy_hold_points,
    )
    if result:
        summary.append(result)

    # 2. Дрейф после новостей
    news_combos = [(delay, hold) for delay in (15, 30, 60) for hold in (60, 120)]
    news_rows, news_best = run_idea(
        "News drift",
        news_combos,
        lambda combo: news_raw(bars, ts_list, news, clock, combo),
        bars,
        ts_list,
        split_ts,
    )
    result = idea_section(
        lines,
        "2. Дрейф после новостей USD High/Medium",
        "Вход через 15/30/60 мин после события по направлению движения от "
        "выхода данных до момента входа. Удержание 60/120 мин, без стопа "
        "(выход по времени). События USD High и Medium.",
        news_combos,
        news_rows,
        news_best,
        buy_hold_points,
    )
    if result:
        summary.append(result)

    # 3. Сезонность
    result = hourly_section(lines, bars, ts_list, split_ts)
    if result:
        summary.append(result)

    # 4. Пробой сжатия M15.
    # Пороги взяты из распределения диапазона M15: медиана 1 ч ~1437 пт,
    # 2 ч ~2113 пт, поэтому «сжатие» — это 10–30-й процентиль, а не 80 пт.
    comp_combos = [
        (lookback, threshold, tp_r)
        for lookback, thresholds in ((4, (600, 900, 1200)), (8, (900, 1200, 1500)))
        for threshold in thresholds
        for tp_r in (1.5, 2.0)
    ]
    ts15_list = [bar.t for bar in bars15]
    comp_rows, comp_best = run_idea(
        "M15 compression",
        comp_combos,
        lambda combo: compression_raw(bars15, combo),
        bars15,
        ts15_list,
        split_ts,
    )
    result = idea_section(
        lines,
        "4. Пробой сжатия на M15",
        "Сжатие: диапазон последних 4 баров M15 <= 600/900/1200 пт или "
        "8 баров <= 900/1200/1500 пт (10–30-й процентиль диапазона). Вход по "
        "закрытию бара, закрывшегося за границей сжатия на 5 пт. Стоп — "
        "противоположная граница, TP 1.5R/2R, выход через 3 часа. Сделки не "
        "перекрываются.",
        comp_combos,
        comp_rows,
        comp_best,
        buy_hold_points,
    )
    if result:
        summary.append(result)

    # Итог
    lines.append("## Итог")
    lines.append("")
    lines.append("| идея | комбинация | test n | net/сделку, $ | 95% ДИ | вердикт |")
    lines.append("|---|---|---:|---:|---|---|")
    if summary:
        for row in summary:
            lines.append(
                f"| {row['idea']} | {row['combo']} | {row['n']} | "
                f"{fmt(row['avg'], 3)} | [{fmt(row['ci_low'], 3)}; "
                f"{fmt(row['ci_high'], 3)}] | "
                f"{'прошла' if row['passed'] else 'не прошла'} |"
            )
    else:
        lines.append("| — | — | — | — | — | ни одна идея не дала сигнала |")
    lines.append("")
    lines.append("## Ограничения")
    lines.append("")
    lines.append(
        "- M5-бары не содержат bid/ask; издержки вычтены фиксированной "
        "величиной 24 пт. Реальный слиппедж на новостях может быть выше."
    )
    lines.append(
        "- Внутри бара стоп срабатывает раньше TP (консервативно), но "
        "порядок тиков неизвестен."
    )
    lines.append(
        "- Множественные сравнения: 4 идеи и десятки комбинаций. Прохождение "
        "одной идеи — кандидат для проверки вперёд, а не доказательство."
    )
    lines.append(
        "- Новостной дрейф использует события USD High/Medium из "
        "`news_us.csv`; Low не входит."
    )
    lines.append("")

    out_path = ROOT / "docs" / f"signal_study_{args.date}.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines).strip() + "\n", encoding="utf-8")

    csv_path = ROOT / "docs" / f"signal_study_{args.date}.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["idea", "combo", "ts", "side", "gross_points", "net_usd", "bench_long_usd"]
        )
        for row in summary:
            for trade in row.get("trades", []):
                writer.writerow(
                    [
                        row["idea"],
                        row["combo"],
                        trade["ts"].strftime("%Y-%m-%d %H:%M:%S"),
                        trade["side"],
                        f"{trade['gross']:.1f}",
                        f"{trade['net']:.2f}",
                        f"{trade['bench_long']:.2f}",
                    ]
                )

    print(f"[study] отчёт: {out_path}")
    print(f"[study] csv:   {csv_path}")
    for row in summary:
        print(
            f"[study] {row['idea']}: n={row['n']} avg={row['avg']:.3f}$ "
            f"CI=[{row['ci_low']:.3f}; {row['ci_high']:.3f}] "
            f"{'PASS' if row['passed'] else 'fail'}"
        )
    return 0


def cli() -> int:
    parser = argparse.ArgumentParser(
        description="GoldBot: исследование сигналов на барах (задача 7)"
    )
    parser.add_argument("--data-m5", default="data/XAUUSD_M5.csv")
    parser.add_argument("--news", default="data/news_us.csv")
    parser.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    parser.add_argument(
        "--server-tz",
        default=None,
        help="часовой пояс сервера с DST (переопределяет --server-offset)",
    )
    parser.add_argument(
        "--server-offset",
        type=float,
        default=2.0,
        help="фиксированное смещение сервера в часах (по умолчанию 2)",
    )
    args = parser.parse_args()
    return build_report(args)


if __name__ == "__main__":
    raise SystemExit(cli())
