"""Оффлайн-анализ живого эксперимента (ТЗ 2026-12-06).

Вход: тики `data/ticks/XAUUSD_YYYYMMDD.csv.gz`, shadow-логи
`data/shadow_<variant>.csv`, журналы `data/micro_<variant>.csv`.
Выход: `docs/forward_<experiment_id>.md` и `docs/forward_<experiment_id>.csv`.

Считает forward-return и MFE/MAE сигналов по тикам, метрики сделок, разность
с контролем, bootstrap-ДИ и перестановочный тест. Ничего не торгует.

Режим `--filters` — офлайн-эксперименты с фильтрами на shadow-данных
(задача 6 ТЗ): кап спреда, ATR M1(14) и исключение новостных окон. Сетка
фиксирована в коде (8 комбинаций) и печатается в отчёте до результатов.

Запуск:
    py -3.13 analyze_forward.py --experiment-id 20261208
    py -3.13 analyze_forward.py --variant v2 --control v5a --experiment-id test
    py -3.13 analyze_forward.py --experiment-id 20261208 --filters
    py -3.13 analyze_forward.py --audit --experiment-id pilot-20261207

Сравнение варианта с контролем дублируется внутри одинаковых часов UTC:
часы, где у одной из сторон нет сделок, из этого сравнения исключаются.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import random
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from goldbot.config import ROOT

HORIZONS = (5, 10, 20, 30, 60, 120, 180, 240, 300)
CONTROL = {
    "v1": "",
    "v2": "v5a",
    "v3": "v5b",
    "v4": "",
    "v5a": "",
    "v5b": "",
    "v6": "v6b",
    "v6b": "",
}

# Прокси-горизонт удержания для офлайн-фильтров (секунды). Точный replay
# выходов не делается: это оценка качества сигналов, а не PnL варианта.
HOLD_SECONDS = {
    "v1": 120,
    "v2": 180,
    "v3": 300,
    "v4": 180,
    "v5a": 180,
    "v5b": 300,
    "v6": 300,
    "v6b": 300,
}

POINT = 0.01
COST_POINTS = 24.0
USD_PER_POINT = 0.01

# Задача 6 ТЗ: фиксированная сетка, не более 12 комбинаций. OFAT:
# baseline + каждый кап спреда + каждый порог ATR + новостное окно.
FILTER_GRID = [
    ("baseline (spread<=18)", 18, 0.0, False),
    ("spread<=10", 10, 0.0, False),
    ("spread<=12", 12, 0.0, False),
    ("spread<=14", 14, 0.0, False),
    ("ATR>=3*24=72", 18, 72.0, False),
    ("ATR>=4*24=96", 18, 96.0, False),
    ("ATR>=5*24=120", 18, 120.0, False),
    ("news +/-15m", 18, 0.0, True),
]


def _parse_ms(text: str) -> int:
    try:
        moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc
        )
        return int(moment.timestamp() * 1000)
    except (TypeError, ValueError):
        return 0


def _read_meta(day: str) -> dict:
    path = ROOT / "data" / "ticks" / f"meta_{day}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _tick_path(day: str) -> Path:
    """Файл тиков за день. Пишется как <symbol>_<day>.csv.gz, символ может быть
    XAUUSDb или XAUUSD — берём то, что есть."""
    tick_dir = ROOT / "data" / "ticks"
    for name in (f"XAUUSDb_{day}.csv.gz", f"XAUUSD_{day}.csv.gz"):
        path = tick_dir / name
        if path.exists():
            return path
    found = sorted(tick_dir.glob(f"*_{day}.csv.gz"))
    return found[0] if found else tick_dir / f"XAUUSD_{day}.csv.gz"


def _load_ticks(day: str) -> tuple[list[int], list[float]]:
    path = _tick_path(day)
    if not path.exists():
        return [], []
    meta = _read_meta(day)
    offset = int(meta.get("server_offset_hours") or 2)
    stamps: list[int] = []
    mids: list[float] = []
    import gzip

    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                try:
                    server_ms = int(row["time_msc"])
                    bid = float(row["bid"])
                    ask = float(row["ask"])
                except (KeyError, TypeError, ValueError):
                    continue
                stamps.append(server_ms - offset * 3_600_000)
                mids.append((bid + ask) / 2.0)
    except (OSError, EOFError):
        # Файл могли копировать, пока рекордер в него писал: берём прочитанное.
        pass
    if stamps != sorted(stamps):
        pairs = sorted(zip(stamps, mids))
        stamps = [pair[0] for pair in pairs]
        mids = [pair[1] for pair in pairs]
    if any(stamps[i] == stamps[i - 1] for i in range(1, len(stamps))):
        # Два процесса рекордера могли писать один и тот же тик.
        uniq_stamps: list[int] = []
        uniq_mids: list[float] = []
        for stamp, mid in zip(stamps, mids):
            if uniq_stamps and stamp == uniq_stamps[-1]:
                continue
            uniq_stamps.append(stamp)
            uniq_mids.append(mid)
        stamps, mids = uniq_stamps, uniq_mids
    return stamps, mids


class TickStore:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[list[int], list[float]]] = {}
        self._m1_cache: dict[str, tuple[list[int], list[tuple]]] = {}

    def get(self, day: str) -> tuple[list[int], list[float]]:
        if day not in self._cache:
            self._cache[day] = _load_ticks(day)
        return self._cache[day]

    def _m1_data(self, day: str) -> tuple[list[int], list[tuple]]:
        """M1-бары из тиков: (минута UTC, high, low, close)."""
        if day in self._m1_cache:
            return self._m1_cache[day]
        stamps, mids = self.get(day)
        bars: list[tuple[int, float, float, float]] = []
        current = None
        high = low = close = 0.0
        for stamp, mid in zip(stamps, mids):
            minute = stamp // 60_000
            if minute != current:
                if current is not None:
                    bars.append((current, high, low, close))
                current = minute
                high = low = close = mid
            else:
                high = max(high, mid)
                low = min(low, mid)
                close = mid
        if current is not None:
            bars.append((current, high, low, close))
        minutes = [bar[0] for bar in bars]
        self._m1_cache[day] = (minutes, bars)
        return minutes, bars

    def m1_atr(self, ts_msc: int, period: int = 14) -> float | None:
        day = datetime.fromtimestamp(ts_msc / 1000, tz=timezone.utc).strftime(
            "%Y%m%d"
        )
        minutes, bars = self._m1_data(day)
        if len(bars) < period + 1:
            return None
        index = bisect.bisect_right(minutes, ts_msc // 60_000) - 1
        if index < period:
            return None
        trs = []
        for k in range(index - period + 1, index + 1):
            _minute, high, low, _close = bars[k]
            prev_close = bars[k - 1][3]
            trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
        return (sum(trs) / len(trs)) / POINT

    def forward(self, ts_msc: int, side: str) -> dict:
        day = datetime.fromtimestamp(ts_msc / 1000, tz=timezone.utc).strftime(
            "%Y%m%d"
        )
        stamps, mids = self.get(day)
        if not stamps:
            return {}
        # Хвост может уходить в следующие сутки — добавляем их, если есть.
        if ts_msc > stamps[-1]:
            next_day = (
                datetime.fromtimestamp(ts_msc / 1000, tz=timezone.utc)
                .replace(hour=0, minute=0, second=0, microsecond=0)
            )
            import datetime as dt

            nxt = (next_day + dt.timedelta(days=1)).strftime("%Y%m%d")
            s2, m2 = self.get(nxt)
            if s2:
                stamps = stamps + s2
                mids = mids + m2
        lo, hi = 0, len(stamps)
        while lo < hi:
            mid = (lo + hi) // 2
            if stamps[mid] < ts_msc:
                lo = mid + 1
            else:
                hi = mid
        if lo >= len(stamps):
            return {}
        # Сигнал до начала записи тиков (или после её конца в дыре): ближайший
        # тик далеко, считать forward от него нельзя — иначе получим ложный 0.
        if stamps[lo] - ts_msc > 2000:
            return {}
        base = mids[lo]
        sign = 1.0 if side == "buy" else -1.0
        result = {"base_mid": base, "entry_index": lo}
        for horizon in HORIZONS:
            target = ts_msc + horizon * 1000
            j = lo
            while j < len(stamps) and stamps[j] < target:
                j += 1
            if j >= len(stamps):
                result[f"ret_{horizon}"] = None
                result[f"mfe_{horizon}"] = None
                result[f"mae_{horizon}"] = None
                continue
            window = mids[lo : j + 1]
            signed = [sign * (value - base) for value in window]
            result[f"ret_{horizon}"] = signed[-1]
            result[f"mfe_{horizon}"] = max(signed)
            result[f"mae_{horizon}"] = min(signed)
        return result


def _shadow_path(variant: str) -> Path:
    """Файл shadow-лога варианта.

    В эксперименте все варианты могут писать в один `shadow_v1.csv` с колонкой
    `variant`; если отдельного файла нет — читаем общий.
    """
    per_variant = ROOT / "data" / f"shadow_{variant}.csv"
    if per_variant.exists():
        return per_variant
    return ROOT / "data" / "shadow_v1.csv"


def _read_shadow(
    path: Path, experiment: str | None = None, variant: str | None = None
) -> list[dict]:
    try:
        # errors="replace": файл могут дописывать параллельно, и в него иногда
        # попадает строка в другой кодировке — она не должна ронять анализ.
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return []
    if experiment and rows and "experiment_id" in rows[0]:
        rows = [
            row
            for row in rows
            if str(row.get("experiment_id") or "").strip() in ("", experiment)
        ]
    if variant and rows and "variant" in rows[0]:
        rows = [
            row
            for row in rows
            if str(row.get("variant") or "").strip() in ("", variant)
        ]
    return rows


def _read_trades(path: Path, experiment: str | None = None) -> tuple[list[dict], int]:
    try:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return [], 0
    out = []
    skipped = 0
    for row in rows:
        if experiment:
            row_experiment = str(row.get("experiment_id") or "").strip()
            if row_experiment != experiment:
                skipped += 1
                continue
        if row.get("event") not in ("close", "paper_close"):
            continue
        try:
            profit = float(row.get("profit") or 0)
        except (TypeError, ValueError):
            continue
        fill_ms = int(row.get("fill_ts_msc") or 0)
        close_ms = _parse_ms(row.get("ts_utc") or "")
        duration = (close_ms - fill_ms) / 1000.0 if fill_ms and close_ms else None
        out.append(
            {
                "profit": profit,
                "side": row.get("side") or "",
                "reason": row.get("exit_reason") or row.get("reason") or "",
                "duration": duration,
                "ts_msc": close_ms,
                "spread": float(row.get("spread_at_signal") or 0),
            }
        )
    return out, skipped


def _metrics(values: list[float]) -> dict:
    if not values:
        return {
            "n": 0,
            "net": 0.0,
            "avg": 0.0,
            "win": 0.0,
            "pf": 0.0,
            "dd": 0.0,
            "worst": 0.0,
            "fast_loss": 0.0,
        }
    wins = [v for v in values if v > 0]
    losses = [v for v in values if v < 0]
    equity = 0.0
    peak = 0.0
    dd = 0.0
    for value in values:
        equity += value
        peak = max(peak, equity)
        dd = min(dd, equity - peak)
    return {
        "n": len(values),
        "net": sum(values),
        "avg": sum(values) / len(values),
        "win": 100.0 * len(wins) / len(values),
        "pf": (sum(wins) / abs(sum(losses))) if losses else float("inf"),
        "dd": dd,
        "worst": min(values),
        "fast_loss": 0.0,
    }


def _bootstrap_ci(values: list[float], rounds: int = 10000) -> tuple[float, float]:
    if len(values) < 2:
        return (0.0, 0.0)
    rng = random.Random(42)
    means = []
    n = len(values)
    for _ in range(rounds):
        means.append(sum(values[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()
    return (means[int(0.025 * rounds)], means[int(0.975 * rounds)])


def _bootstrap_diff(
    a: list[float], b: list[float], rounds: int = 10000
) -> tuple[float, float]:
    if len(a) < 2 or len(b) < 2:
        return (0.0, 0.0)
    rng = random.Random(43)
    diffs = []
    for _ in range(rounds):
        mean_a = sum(a[rng.randrange(len(a))] for _ in range(len(a))) / len(a)
        mean_b = sum(b[rng.randrange(len(b))] for _ in range(len(b))) / len(b)
        diffs.append(mean_a - mean_b)
    diffs.sort()
    return (diffs[int(0.025 * rounds)], diffs[int(0.975 * rounds)])


def _permutation_p(a: list[float], b: list[float], rounds: int = 10000) -> float:
    if not a or not b:
        return 1.0
    observed = abs(sum(a) / len(a) - sum(b) / len(b))
    pool = a + b
    rng = random.Random(7)
    hits = 0
    for _ in range(rounds):
        rng.shuffle(pool)
        left = pool[: len(a)]
        right = pool[len(a) :]
        diff = abs(sum(left) / len(left) - sum(right) / len(right))
        if diff >= observed:
            hits += 1
    return hits / rounds


def _fmt(value, digits: int = 2) -> str:
    if value is None:
        return "—"
    if isinstance(value, float) and math.isinf(value):
        return "∞"
    return f"{value:.{digits}f}"


def _hour(ts_msc: int) -> int:
    return datetime.fromtimestamp(ts_msc / 1000, tz=timezone.utc).hour


def _hour_groups(rows: list[dict]) -> dict[int, list[float]]:
    groups: dict[int, list[float]] = defaultdict(list)
    for row in rows:
        if row.get("ts_msc"):
            groups[_hour(row["ts_msc"])].append(row["profit"])
    return groups


def _same_hours(
    a_rows: list[dict], b_rows: list[dict]
) -> tuple[list[int], list[float], list[float], int, int]:
    """Оставляет сделки только в часах UTC, где торговали обе стороны."""
    ga = _hour_groups(a_rows)
    gb = _hour_groups(b_rows)
    common = sorted(set(ga) & set(gb))
    keep = set(common)
    a = [value for hour in common for value in ga[hour]]
    b = [value for hour in common for value in gb[hour]]
    dropped_a = sum(len(values) for hour, values in ga.items() if hour not in keep)
    dropped_b = sum(len(values) for hour, values in gb.items() if hour not in keep)
    return common, a, b, dropped_a, dropped_b


def analyze(args) -> int:
    experiment = args.experiment_id or datetime.now().strftime("%Y%m%d")
    variants = args.variant or [
        "v1", "v2", "v3", "v4", "v5a", "v5b", "v6", "v6b"
    ]
    store = TickStore()
    report: list[str] = []
    csv_rows: list[dict] = []
    trade_nets: dict[str, list[float]] = {}
    trade_rows: dict[str, list[dict]] = {}
    shadow_stats: dict[str, dict[int, list[float]]] = {}
    skipped_journal: dict[str, int] = {}

    report.append(f"# Forward-анализ эксперимента `{experiment}`")
    report.append("")
    report.append(f"Дата отчёта: {datetime.now().strftime('%Y-%m-%d %H:%M')}.")
    report.append("")

    for variant in variants:
        shadow_path = _shadow_path(variant)
        journal_path = ROOT / "data" / f"micro_{variant}.csv"
        shadow = _read_shadow(shadow_path, args.experiment_id, variant)
        trades, skipped = _read_trades(journal_path, args.experiment_id)
        skipped_journal[variant] = skipped
        trade_nets[variant] = [row["profit"] for row in trades]
        trade_rows[variant] = trades

        # Forward-return по shadow-сигналам.
        per_horizon: dict[int, list[float]] = defaultdict(list)
        for row in shadow:
            try:
                ts_msc = int(row.get("ts_msc") or 0)
            except (TypeError, ValueError):
                continue
            side = str(row.get("side") or "")
            if ts_msc <= 0 or side not in ("buy", "sell"):
                continue
            forward = store.forward(ts_msc, side)
            if not forward:
                continue
            csv_rows.append(
                {
                    "kind": "signal",
                    "variant": variant,
                    "ts_msc": ts_msc,
                    "side": side,
                    "skip_reason": row.get("skip_reason") or "",
                    "spread": row.get("spread") or "",
                    "base_mid": forward.get("base_mid"),
                    **{
                        f"ret_{h}": forward.get(f"ret_{h}")
                        for h in HORIZONS
                    },
                }
            )
            for horizon in HORIZONS:
                value = forward.get(f"ret_{horizon}")
                if value is not None:
                    per_horizon[horizon].append(value)
        shadow_stats[variant] = per_horizon

        for row in trades:
            csv_rows.append(
                {
                    "kind": "trade",
                    "variant": variant,
                    "ts_msc": row["ts_msc"],
                    "side": row["side"],
                    "exit_reason": row["reason"],
                    "duration": row["duration"],
                    "profit": row["profit"],
                }
            )

    # --- таблица сделок ---
    report.append("## Сделки")
    report.append("")
    report.append(
        "| вариант | сделок | net, $ | net/сделку | win% | PF | max DD | худшая |"
    )
    report.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    for variant in variants:
        metrics = _metrics(trade_nets.get(variant, []))
        report.append(
            f"| {variant} | {metrics['n']} | {_fmt(metrics['net'])} | "
            f"{_fmt(metrics['avg'], 3)} | {_fmt(metrics['win'], 1)} | "
            f"{_fmt(metrics['pf'])} | {_fmt(metrics['dd'])} | "
            f"{_fmt(metrics['worst'])} |"
        )
    report.append("")
    total_skipped = sum(skipped_journal.values())
    if total_skipped:
        report.append(
            "Из журналов исключены строки с другим `experiment_id`: "
            + ", ".join(
                f"{variant} — {count}"
                for variant, count in skipped_journal.items()
                if count
            )
            + ". Данные прошлых прогонов в отчёт не попадают."
        )
        report.append("")

    # --- forward-return shadow ---
    report.append("## Forward-return сигналов ($, до издержек)")
    report.append("")
    header = "| вариант | сигналов | " + " | ".join(f"{h} с" for h in HORIZONS) + " |"
    report.append(header)
    report.append("|---|---:|" + "|".join("---:" for _ in HORIZONS) + "|")
    for variant in variants:
        per_horizon = shadow_stats.get(variant, {})
        count = max((len(values) for values in per_horizon.values()), default=0)
        cells = []
        for horizon in HORIZONS:
            values = per_horizon.get(horizon, [])
            cells.append(_fmt(sum(values) / len(values), 2) if values else "—")
        report.append(f"| {variant} | {count} | " + " | ".join(cells) + " |")
    report.append("")
    report.append(
        "Это движение mid в сторону сигнала, в долларах, от момента сигнала. "
        "Из него ещё нужно вычесть спред 12 пт (0.12 $), комиссию 5 пт (0.05 $) "
        "и слиппедж, чтобы получить net."
    )
    report.append("")
    report.append(
        "Важно: для лимитных входов это движение от сигнала, а не от цены "
        "входа — часть его уходит на подход к лимиту. Для оценки edge входа "
        "считать forward от `fill_ts_msc`, а не от сигнала."
    )
    report.append("")
    thin = [
        variant
        for variant in variants
        if _metrics(trade_nets.get(variant, []))["n"] < 300
    ]
    if thin:
        report.append(
            "**Мало данных (<300 сделок):** "
            + ", ".join(thin)
            + ". До набора минимума выводы делать нельзя."
        )
        report.append("")

    # --- сравнение с контролем ---
    report.append("## Вариант против контроля")
    report.append("")
    report.append("| вариант | контроль | Δ net/сделку, $ | 95% ДИ | p (permutation) |")
    report.append("|---|---|---:|---|---:|")
    pairs: list[tuple[str, str]] = []
    for variant in variants:
        control = args.control or CONTROL.get(variant, "")
        if not control or control not in trade_nets or control == variant:
            continue
        a = trade_nets.get(variant, [])
        b = trade_nets.get(control, [])
        if not a or not b:
            continue
        pairs.append((variant, control))
        diff = sum(a) / len(a) - sum(b) / len(b)
        ci_low, ci_high = _bootstrap_diff(a, b)
        p_value = _permutation_p(a, b)
        report.append(
            f"| {variant} | {control} | {_fmt(diff, 3)} | "
            f"[{_fmt(ci_low, 3)}; {_fmt(ci_high, 3)}] | {_fmt(p_value, 3)} |"
        )
    report.append("")
    report.append(
        "ДИ — bootstrap 95% для разности средних (вариант − контроль). Разность "
        "значима, если интервал не включает 0 и permutation p < 0.05; при малых "
        "выборках это ориентир, а не доказательство."
    )
    report.append("")

    # --- сравнение внутри одинаковых часов ---
    if pairs:
        report.append("## Вариант против контроля внутри одинаковых часов UTC")
        report.append("")
        report.append(
            "| вариант | контроль | общих часов | сделок вариант/контроль "
            "в этих часах | Δ net/сделку, $ | 95% ДИ | p (permutation) | "
            "вне общих часов (вариант/контроль) |"
        )
        report.append("|---|---|---:|---|---:|---|---:|---|")
        detail: list[tuple[str, str, dict[int, list[float]], dict[int, list[float]], list[int]]] = []
        for variant, control in pairs:
            a_rows = trade_rows.get(variant, [])
            b_rows = trade_rows.get(control, [])
            common, a, b, dropped_a, dropped_b = _same_hours(a_rows, b_rows)
            if not common or not a or not b:
                report.append(
                    f"| {variant} | {control} | {len(common)} | — | — | — | — | "
                    f"{dropped_a}/{dropped_b} |"
                )
                continue
            diff = sum(a) / len(a) - sum(b) / len(b)
            ci_low, ci_high = _bootstrap_diff(a, b)
            p_value = _permutation_p(a, b)
            report.append(
                f"| {variant} | {control} | {len(common)} | {len(a)}/{len(b)} | "
                f"{_fmt(diff, 3)} | [{_fmt(ci_low, 3)}; {_fmt(ci_high, 3)}] | "
                f"{_fmt(p_value, 3)} | {dropped_a}/{dropped_b} |"
            )
            detail.append((variant, control, _hour_groups(a_rows), _hour_groups(b_rows), common))
        report.append("")
        report.append(
            "Часы, в которых у одной из сторон нет сделок, исключены из этой "
            "таблицы: иначе разница могла бы объясняться разным временем суток. "
            "Столбец «вне общих часов» показывает, сколько сделок при этом "
            "потеряно, — если потеря велика, сравнение менее надёжно."
        )
        report.append("")
        for variant, control, ga, gb, common in detail:
            if len(common) < 2:
                continue
            report.append(f"### {variant} и {control} по часам")
            report.append("")
            report.append("| час UTC | n вариант | avg вариант, $ | n контроль | avg контроль, $ | Δ, $ |")
            report.append("|---:|---:|---:|---:|---:|---:|")
            for hour in common:
                values_a = ga[hour]
                values_b = gb[hour]
                avg_a = sum(values_a) / len(values_a)
                avg_b = sum(values_b) / len(values_b)
                report.append(
                    f"| {hour:02d} | {len(values_a)} | {_fmt(avg_a, 3)} | "
                    f"{len(values_b)} | {_fmt(avg_b, 3)} | {_fmt(avg_a - avg_b, 3)} |"
                )
            report.append("")

    # --- разрезы ---
    report.append("## Разрезы по часу UTC (осторожно: множественные сравнения)")
    report.append("")
    for variant in variants:
        trades = trade_rows.get(variant, [])
        if len(trades) < 20:
            continue
        by_hour: dict[int, list[float]] = defaultdict(list)
        by_side: dict[str, list[float]] = defaultdict(list)
        for row in trades:
            by_hour[_hour(row["ts_msc"])].append(row["profit"])
            by_side[row["side"]].append(row["profit"])
        best_hours = sorted(
            by_hour.items(), key=lambda item: sum(item[1]) / len(item[1]), reverse=True
        )[:3]
        report.append(
            f"- **{variant}**: "
            + " · ".join(
                f"{hour:02d}:00 n={len(values)} avg={_fmt(sum(values)/len(values), 3)}"
                for hour, values in best_hours
            )
            + " · "
            + " · ".join(
                f"{side}: n={len(values)} avg={_fmt(sum(values)/len(values), 3)}"
                for side, values in by_side.items()
            )
        )
    report.append("")

    # --- запись ---
    docs = ROOT / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    md_path = docs / f"forward_{experiment}.md"
    csv_path = docs / f"forward_{experiment}.csv"
    md_path.write_text("\n".join(report).strip() + "\n", encoding="utf-8")

    fieldnames = sorted({key for row in csv_rows for key in row})
    with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(csv_rows)

    print(f"[forward] отчёт: {md_path}")
    print(f"[forward] csv:   {csv_path}")
    print(f"[forward] строк: {len(csv_rows)}")
    return 0


# ---------------------------------------------------------------------------
# Задача 6: офлайн-фильтры на shadow-данных
# ---------------------------------------------------------------------------
def _load_news_times() -> list[int]:
    path = ROOT / "data" / "news_us.csv"
    events: list[int] = []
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
            events.append(int(when.timestamp() * 1000))
    events.sort()
    return events


def _near_news(ts_msc: int, events: list[int], window_min: int = 15) -> bool:
    if not events:
        return False
    window = window_min * 60_000
    index = bisect.bisect_left(events, ts_msc - window)
    return index < len(events) and events[index] <= ts_msc + window


def _filter_metric(values: list[float], rounds: int = 2000) -> dict:
    if not values:
        return {"n": 0, "avg": 0.0, "total": 0.0, "ci_low": 0.0, "ci_high": 0.0}
    ci_low, ci_high = _bootstrap_ci(values, rounds=rounds)
    return {
        "n": len(values),
        "avg": sum(values) / len(values),
        "total": sum(values),
        "ci_low": ci_low,
        "ci_high": ci_high,
    }


def filter_study(args) -> int:
    experiment = args.experiment_id or datetime.now().strftime("%Y%m%d")
    variants = args.variant or ["v1", "v2", "v3", "v4"]
    store = TickStore()
    news_times = _load_news_times()

    report: list[str] = []
    report.append(f"# Офлайн-фильтры на shadow-данных — `{experiment}`")
    report.append("")
    report.append(f"Дата отчёта: {datetime.now().strftime('%Y-%m-%d %H:%M')}.")
    report.append("")
    report.append("## Методика")
    report.append("")
    report.append(
        f"- Издержки: **{COST_POINTS:.0f} пт** на круг (спред 12 + комиссия 5 + "
        "слиппедж 7). Net = движение mid в сторону сигнала за горизонт "
        "удержания минус 24 пт."
    )
    report.append(
        "- Это оценка качества сигналов, а не точный replay выходов варианта. "
        "Горизонты: V1 120 с, V2/V4 180 с, V3 300 с."
    )
    report.append(
        "- ATR M1(14) считается по тикам (mid), новостное окно — USD "
        "High/Medium ±15 мин из `data/news_us.csv`."
    )
    report.append(
        "- Сетка зафиксирована в коде до прогона (8 комбинаций, OFAT): "
        + "; ".join(item[0] for item in FILTER_GRID)
        + "."
    )
    report.append(
        "- Победитель на первой 60% сигналов НЕ принимается: его нужно "
        "проверить вперёд новым `experiment_id` на новом периоде."
    )
    report.append("")

    any_data = False
    for variant in variants:
        shadow = _read_shadow(_shadow_path(variant), args.experiment_id, variant)
        if not shadow:
            continue
        horizon = HOLD_SECONDS.get(variant, 180)
        signals = []
        for row in shadow:
            try:
                ts_msc = int(row.get("ts_msc") or 0)
                spread = float(row.get("spread") or 0)
            except (TypeError, ValueError):
                continue
            side = str(row.get("side") or "")
            if ts_msc <= 0 or side not in ("buy", "sell"):
                continue
            forward = store.forward(ts_msc, side)
            value = forward.get(f"ret_{horizon}") if forward else None
            if value is None:
                continue
            signals.append(
                {
                    "ts": ts_msc,
                    "spread": spread,
                    "atr": store.m1_atr(ts_msc),
                    "news": _near_news(ts_msc, news_times),
                    "net": (value - COST_POINTS) * USD_PER_POINT,
                }
            )
        if not signals:
            continue
        any_data = True
        signals.sort(key=lambda item: item["ts"])
        split_at = (
            signals[int(len(signals) * 0.6)]["ts"]
            if len(signals) > 1
            else signals[0]["ts"]
        )
        first = [s for s in signals if s["ts"] < split_at]
        second = [s for s in signals if s["ts"] >= split_at]

        report.append(f"## {variant}")
        report.append("")
        report.append(
            f"Сигналов с покрытием тиками: {len(signals)} "
            f"(первая 60%: {len(first)}, последняя 40%: {len(second)}); "
            f"горизонт {horizon} с."
        )
        report.append("")
        report.append(
            "| фильтр | n | net/сделку, $ | всего, $ | 95% ДИ | "
            "n 60% | avg 60%, $ | n 40% | avg 40%, $ |"
        )
        report.append("|---|---:|---:|---:|---|---:|---:|---:|---:|")
        best_first = None
        for label, spread_cap, atr_min, news_on in FILTER_GRID:
            kept = [
                s
                for s in signals
                if s["spread"] <= spread_cap
                and (atr_min <= 0 or (s["atr"] is not None and s["atr"] >= atr_min))
                and (not news_on or not s["news"])
            ]
            kept_first = [s for s in kept if s["ts"] < split_at]
            kept_second = [s for s in kept if s["ts"] >= split_at]
            stats = _filter_metric([s["net"] for s in kept])
            stats_first = _filter_metric([s["net"] for s in kept_first])
            stats_second = _filter_metric([s["net"] for s in kept_second])
            report.append(
                f"| {label} | {stats['n']} | {_fmt(stats['avg'], 3)} | "
                f"{_fmt(stats['total'], 2)} | "
                f"[{_fmt(stats['ci_low'], 3)}; {_fmt(stats['ci_high'], 3)}] | "
                f"{stats_first['n']} | {_fmt(stats_first['avg'], 3)} | "
                f"{stats_second['n']} | {_fmt(stats_second['avg'], 3)} |"
            )
            if len(kept_first) >= 30 and (
                best_first is None or stats_first["avg"] > best_first[1]
            ):
                best_first = (
                    label,
                    stats_first["avg"],
                    stats_first["n"],
                    kept_second,
                )
        report.append("")
        if best_first is not None:
            label, avg_first, n_first, kept_second = best_first
            stats_second = _filter_metric([s["net"] for s in kept_second])
            report.append(
                f"Лучший на первой 60%: **{label}** "
                f"(avg {_fmt(avg_first, 3)} $, n={n_first}). На последних 40%: "
                f"avg {_fmt(stats_second['avg'], 3)} $, n={stats_second['n']}, "
                f"ДИ [{_fmt(stats_second['ci_low'], 3)}; "
                f"{_fmt(stats_second['ci_high'], 3)}]."
            )
            report.append(
                "Это внутренняя проверка устойчивости, а не forward-валидация. "
                "Решение — только после нового периода с новым `experiment_id`."
            )
            report.append("")

    if not any_data:
        report.append(
            "Нет shadow-сигналов с покрытием тиками. Запустите тик-рекордер и "
            "варианты, затем повторите."
        )
        report.append("")

    docs = ROOT / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    path = docs / f"filters_{experiment}.md"
    path.write_text("\n".join(report).strip() + "\n", encoding="utf-8")
    print(f"[filters] отчёт: {path}")
    return 0


# ---------------------------------------------------------------------------
# Аудит пробного дня: журналы, shadow, тики, дыры (ТЗ, шаг «пробный день»)
# ---------------------------------------------------------------------------
AUDIT_JOURNAL_COLUMNS = [
    "ts_utc",
    "event",
    "side",
    "price",
    "sl",
    "tp",
    "ticket",
    "lot",
    "reason",
    "profit",
    "note",
    "experiment_id",
    "git_commit",
    "variant",
    "signal_ts_msc",
    "order_sent_ts_msc",
    "fill_ts_msc",
    "latency_ms",
    "requested_price",
    "fill_price",
    "slippage_points",
    "spread_at_signal",
    "spread_at_fill",
    "exit_reason",
    "mfe_points",
    "mae_points",
]
AUDIT_ENTRY_EVENTS = {"open", "paper_open"}
AUDIT_EXIT_EVENTS = {"close", "paper_close"}
AUDIT_RANDOM_VARIANTS = {"v5a", "v5b", "v6b"}
AUDIT_COMMON_FIELDS = ["experiment_id", "git_commit", "variant"]
AUDIT_ENTRY_FIELDS = [
    "signal_ts_msc",
    "order_sent_ts_msc",
    "fill_ts_msc",
    "latency_ms",
    "requested_price",
    "fill_price",
    "slippage_points",
    "spread_at_signal",
    "spread_at_fill",
]
AUDIT_EXIT_FIELDS = [
    "fill_ts_msc",
    "exit_reason",
    "mfe_points",
    "mae_points",
    "profit",
    "spread_at_fill",
]
GAP_RE = re.compile(
    r"gap=([0-9.]+)s\s+from=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
    r"\s+to=(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
)
LOG_START_RE = re.compile(
    r"эксперимент:\s*(\S+)\s*\|\s*вариант\s*(\S+)\s*\|\s*commit\s*(\S+)"
)
LOG_RATE_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*вход/ч")
LOG_SEED_RE = re.compile(r"seed\s+(\d+)")


def _read_header(path: Path) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            return next(csv.reader(fh), [])
    except OSError:
        return []


def _journal_rows(path: Path) -> list[dict]:
    try:
        with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def _fill_cell(rows: list[dict], field: str) -> str:
    if not rows:
        return "—"
    filled = sum(1 for row in rows if str(row.get(field) or "").strip())
    return f"{100.0 * filled / len(rows):.1f}% ({len(rows)})"


def _num(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _log_info(path: Path, experiment: str | None = None) -> dict:
    info = {"rate": "", "seed": "", "experiment": "", "variant": "", "commit": "", "random_lines": 0}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return info
    start = 0
    if experiment:
        for index, line in enumerate(lines):
            match = LOG_START_RE.search(line)
            if match and match.group(1) == experiment:
                start = index
    for line in lines[start:]:
        if "[RANDOM]" in line:
            info["random_lines"] += 1
        match = LOG_START_RE.search(line)
        if match:
            info["experiment"] = match.group(1)
            info["variant"] = match.group(2)
            info["commit"] = match.group(3)
        match = LOG_RATE_RE.search(line)
        if match:
            info["rate"] = match.group(1)
        match = LOG_SEED_RE.search(line)
        if match:
            info["seed"] = match.group(1)
    return info


def _scan_tick_day(day: str) -> dict | None:
    import gzip

    path = _tick_path(day)
    if not path.exists():
        return None
    count = 0
    first = last = ""
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            fh.readline()
            for line in fh:
                if not line.strip():
                    continue
                parts = line.split(",", 3)
                if len(parts) < 3 or not parts[0].isdigit():
                    continue
                moment = parts[2]
                if not first:
                    first = moment
                last = moment
                count += 1
    except (OSError, EOFError):
        # Файл могли копировать, пока рекордер писал: берём прочитанное.
        pass
    if count == 0:
        return None
    return {
        "day": day,
        "count": count,
        "first": first,
        "last": last,
        "size": path.stat().st_size,
    }


def _read_gaps() -> list[tuple[float, str, str]]:
    path = ROOT / "data" / "ticks" / "gaps.log"
    gaps: list[tuple[float, str, str]] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return gaps
    for line in lines:
        match = GAP_RE.search(line)
        if not match:
            continue
        gaps.append((float(match.group(1)), match.group(2), match.group(3)))
    return gaps


def audit(args) -> int:
    experiment = args.experiment_id or datetime.now().strftime("%Y%m%d")
    variants = args.variant or [
        "v1", "v2", "v3", "v4", "v5a", "v5b", "v6", "v6b"
    ]
    report: list[str] = []
    problems: list[str] = []
    critical: list[str] = []

    report.append(f"# Аудит эксперимента `{experiment}`")
    report.append("")
    report.append(f"Дата отчёта: {datetime.now().strftime('%Y-%m-%d %H:%M')}.")
    report.append("")
    report.append(
        "Проверка заполненности журналов, shadow-логов, тиков и `gaps.log`. "
        "Ничего не торгует и не меняет данные."
    )
    report.append("")

    journals: dict[str, dict] = {}
    shadows: dict[str, list[dict]] = {}

    # --- журналы ---
    report.append("## 1. Журналы")
    report.append("")
    report.append(
        "| вариант | строк всего | строк эксперимента | других id | open | close | "
        "открыто без close | net, $ | другие события |"
    )
    report.append("|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for variant in variants:
        path = ROOT / "data" / f"micro_{variant}.csv"
        header = _read_header(path)
        rows = _journal_rows(path)
        run_rows = [
            row
            for row in rows
            if str(row.get("experiment_id") or "").strip() == experiment
        ]
        other = len(rows) - len(run_rows)
        events = Counter(str(row.get("event") or "") for row in run_rows)
        entry_rows = [row for row in run_rows if row.get("event") in AUDIT_ENTRY_EVENTS]
        exit_rows = [row for row in run_rows if row.get("event") in AUDIT_EXIT_EVENTS]
        profits = [_num(row.get("profit")) for row in exit_rows]
        profits = [value for value in profits if value is not None]
        other_event_text = ", ".join(
            f"{name}={count}"
            for name, count in sorted(events.items())
            if name not in AUDIT_ENTRY_EVENTS | AUDIT_EXIT_EVENTS
        ) or "—"
        missing = [column for column in AUDIT_JOURNAL_COLUMNS if column not in header]
        report.append(
            f"| {variant} | {len(rows)} | {len(run_rows)} | {other} | "
            f"{len(entry_rows)} | {len(exit_rows)} | "
            f"{max(0, len(entry_rows) - len(exit_rows))} | "
            f"{_fmt(sum(profits), 2) if profits else '—'} | {other_event_text} |"
        )
        journals[variant] = {
            "path": path,
            "header": header,
            "rows": rows,
            "run_rows": run_rows,
            "entry_rows": entry_rows,
            "exit_rows": exit_rows,
            "missing": missing,
        }
        if not path.exists():
            problems.append(f"{variant}: нет журнала `{path.name}`.")
        elif not run_rows:
            problems.append(
                f"{variant}: в журнале нет строк с `experiment_id={experiment}`."
            )
        if path.exists() and missing:
            critical.append(
                f"{variant}: в журнале нет колонок {', '.join(missing)} — "
                "журнал старой схемы, анализ будет неполным."
            )
    report.append("")

    # --- заполненность полей ---
    report.append("## 2. Заполненность полей")
    report.append("")
    report.append("| поле | " + " | ".join(variants) + " |")
    report.append("|---|" + "|".join("---:" for _ in variants) + "|")
    for field in AUDIT_COMMON_FIELDS:
        cells = [_fill_cell(journals[v]["run_rows"], field) for v in variants]
        report.append(f"| `{field}` (все строки) | " + " | ".join(cells) + " |")
    for field in AUDIT_ENTRY_FIELDS:
        cells = [_fill_cell(journals[v]["entry_rows"], field) for v in variants]
        report.append(f"| `{field}` (вход) | " + " | ".join(cells) + " |")
    for field in AUDIT_EXIT_FIELDS:
        cells = [_fill_cell(journals[v]["exit_rows"], field) for v in variants]
        report.append(f"| `{field}` (выход) | " + " | ".join(cells) + " |")
    report.append("")
    report.append(
        "В скобках — число строк в знаменателе. Критично, если ключевые поля "
        "входа/выхода заполнены меньше 95%: тогда анализ издержек и MFE/MAE "
        "неполный."
    )
    report.append("")
    for variant in variants:
        info = journals[variant]
        for field, rows_key, label in (
            *((f, "entry_rows", "вход") for f in AUDIT_ENTRY_FIELDS),
            *((f, "exit_rows", "выход") for f in AUDIT_EXIT_FIELDS),
        ):
            rows = info[rows_key]
            if not rows:
                continue
            filled = sum(1 for row in rows if str(row.get(field) or "").strip())
            share = 100.0 * filled / len(rows)
            if share < 95.0:
                critical.append(
                    f"{variant}: `{field}` ({label}) заполнено "
                    f"{share:.1f}% ({filled}/{len(rows)})."
                )

    # --- shadow ---
    report.append("## 3. Shadow-логи")
    report.append("")
    report.append(
        "| вариант | сигналов | свободных | buy | sell | первый UTC | последний UTC | "
        "причины пропуска |"
    )
    report.append("|---|---:|---:|---:|---:|---|---|---|")
    for variant in variants:
        path = _shadow_path(variant)
        rows = _read_shadow(path, experiment, variant)
        shadows[variant] = rows
        is_random = variant in AUDIT_RANDOM_VARIANTS
        stamps = []
        for row in rows:
            try:
                stamp = int(row.get("ts_msc") or 0)
            except (TypeError, ValueError):
                stamp = 0
            if stamp > 0:
                stamps.append(stamp)
        free = sum(1 for row in rows if not str(row.get("skip_reason") or "").strip())
        reasons = Counter(
            str(row.get("skip_reason") or "").strip()
            for row in rows
            if str(row.get("skip_reason") or "").strip()
        )
        reason_text = ", ".join(
            f"{name}={count}" for name, count in reasons.most_common(6)
        ) or "—"
        first = (
            datetime.fromtimestamp(min(stamps) / 1000, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            if stamps
            else "—"
        )
        last = (
            datetime.fromtimestamp(max(stamps) / 1000, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            if stamps
            else "—"
        )
        report.append(
            f"| {variant} | "
            f"{'— (random)' if is_random else len(rows)} | "
            f"{'—' if is_random else free} | "
            f"{sum(1 for row in rows if row.get('side') == 'buy') if not is_random else '—'} | "
            f"{sum(1 for row in rows if row.get('side') == 'sell') if not is_random else '—'} | "
            f"{first} | {last} | "
            f"{'shadow не пишется для random' if is_random else reason_text} |"
        )
        if not rows and journals[variant]["exit_rows"] and not is_random:
            critical.append(
                f"{variant}: есть сделки, но shadow-лог пуст — гейт писал сделки "
                "без сигналов, проверить `shadow_enabled`."
            )
    report.append("")

    # --- V5 против образца ---
    report.append("## 4. Контроль V5 против образца")
    report.append("")
    report.append(
        "| контроль | образец | сигналов/входов контроля | сделок контроля | "
        "сделок образца | отношение сделок | входов [RANDOM] | частота из лога | seed |"
    )
    report.append("|---|---|---:|---:|---:|---:|---:|---|---|")
    for control, sample in (("v5a", "v2"), ("v5b", "v3"), ("v6b", "v6")):
        if control not in journals or sample not in journals:
            continue
        control_trades = len(journals[control]["exit_rows"])
        sample_trades = len(journals[sample]["exit_rows"])
        info = _log_info(ROOT / "data" / f"micro_{control}.log", experiment)
        ratio = (
            f"{control_trades / sample_trades:.2f}"
            if sample_trades
            else "—"
        )
        control_signals = (
            info["random_lines"]
            if control in AUDIT_RANDOM_VARIANTS
            else len(shadows.get(control, []))
        )
        report.append(
            f"| {control} | {sample} | {control_signals} | "
            f"{control_trades} | {sample_trades} | {ratio} | "
            f"{info['random_lines']} | {info['rate'] or '—'} | {info['seed'] or '—'} |"
        )
        if sample_trades and control_trades == 0:
            problems.append(f"{control}: нет ни одной сделки при {sample_trades} у {sample}.")
    report.append("")
    report.append(
        "На одном пробном дне отношение шумное: Poisson даёт большой разброс. "
        "Смотреть только на грубые расхождения (0 сделок, отношение > 3 или < 1/3)."
    )
    report.append("")

    # --- тики ---
    report.append("## 5. Тики")
    report.append("")
    tick_dir = ROOT / "data" / "ticks"
    tick_files = sorted(tick_dir.glob("XAUUSD*_*.csv.gz")) if tick_dir.exists() else []
    data_days = set()
    for variant in variants:
        for row in journals[variant]["run_rows"]:
            text = str(row.get("ts_utc") or "")
            if len(text) >= 10:
                data_days.add(text[:10].replace("-", ""))
        for row in shadows.get(variant, []):
            try:
                stamp = int(row.get("ts_msc") or 0)
            except (TypeError, ValueError):
                stamp = 0
            if stamp > 0:
                data_days.add(
                    datetime.fromtimestamp(stamp / 1000, tz=timezone.utc).strftime(
                        "%Y%m%d"
                    )
                )
    scanned = []
    for path in tick_files:
        day = path.name.split("_")[-1].split(".")[0]
        if data_days and day not in data_days:
            continue
        scanned.append(_scan_tick_day(day))
    scanned = [item for item in scanned if item]
    report.append(
        f"Файлов тиков всего: {len(tick_files)}; проверено по дням ботов: "
        f"{len(scanned)}."
    )
    report.append("")
    if scanned:
        report.append("| день UTC | тиков | первый UTC | последний UTC | часов покрытия |")
        report.append("|---|---:|---|---|---:|")
        for item in scanned:
            try:
                first_dt = datetime.strptime(item["first"], "%Y-%m-%d %H:%M:%S")
                last_dt = datetime.strptime(item["last"], "%Y-%m-%d %H:%M:%S")
                hours = (last_dt - first_dt).total_seconds() / 3600.0
            except (TypeError, ValueError):
                hours = 0.0
            report.append(
                f"| {item['day'][:4]}-{item['day'][4:6]}-{item['day'][6:]} | "
                f"{item['count']} | {item['first']} | "
                f"{item['last']} | {hours:.1f} |"
            )
        report.append("")
    if not tick_files:
        critical.append("нет ни одного файла `data/ticks/XAUUSD*_*.csv.gz`.")
    elif data_days and not scanned:
        critical.append(
            "для дней с данными ботов нет файлов тиков: "
            + ", ".join(sorted(data_days))
            + "."
        )
    offsets = []
    for path in sorted(tick_dir.glob("meta_*.json")) if tick_dir.exists() else []:
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("server_offset_hours") is None:
            continue
        offsets.append(meta.get("server_offset_hours"))
    if offsets:
        report.append(
            "Смещение сервера в meta: "
            + ", ".join(f"UTC{int(value):+d}" for value in sorted(set(offsets)))
            + "."
        )
        if len(set(offsets)) > 1:
            problems.append(
                "в meta разные смещения сервера: "
                + ", ".join(str(value) for value in sorted(set(offsets)))
                + "."
            )
        report.append("")

    # --- дыры ---
    report.append("## 6. Дыры в `gaps.log`")
    report.append("")
    gaps = _read_gaps()
    if not gaps:
        report.append("Записей нет. Это нормально, если дыр не было.")
        report.append("")
    else:
        total_min = sum(item[0] for item in gaps) / 60.0
        largest = sorted(gaps, key=lambda item: item[0], reverse=True)[:10]
        buckets = (
            ("> 2 с", 2.0),
            (">= 30 с", 30.0),
            (">= 60 с", 60.0),
            (">= 300 с", 300.0),
            (">= 900 с", 900.0),
        )
        report.append(
            f"Записей: {len(gaps)}; суммарно {total_min:.1f} мин; "
            f"максимум {largest[0][0]:.1f} с."
        )
        report.append("")
        report.append("| порог | записей |")
        report.append("|---|---:|")
        for label, threshold in buckets:
            report.append(
                f"| {label} | {sum(1 for item in gaps if item[0] >= threshold)} |"
            )
        report.append("")
        report.append("| from (сервер) | to (сервер) | секунд | минут |")
        report.append("|---|---|---:|---:|")
        for seconds, start, end in largest:
            report.append(f"| {start} | {end} | {seconds:.1f} | {seconds / 60.0:.1f} |")
        report.append("")
        report.append(
            "Порог рекордера по умолчанию 2 с, поэтому в лог попадают и мелкие "
            "паузы. Ночной перерыв ~01:00 сервера — ожидаемое обслуживание, его "
            "не надо считать потерей данных. Важны дыры в активные часы."
        )
        report.append("")
        if largest[0][0] >= 3600:
            problems.append(
                f"в gaps.log есть дыра {largest[0][0] / 60.0:.0f} мин "
                f"({largest[0][1]} → {largest[0][2]}) — проверить, не ночной ли это перерыв."
            )

    # --- проверки целостности ---
    report.append("## 7. Проверки целостности")
    report.append("")
    checks: list[str] = []
    for variant in variants:
        info = journals[variant]
        variants_seen = Counter(
            str(row.get("variant") or "").strip() for row in info["run_rows"]
        )
        commits = Counter(
            str(row.get("git_commit") or "").strip() for row in info["run_rows"]
        )
        if variants_seen and set(variants_seen) - {variant, ""}:
            checks.append(
                f"{variant}: в журнале поле `variant` содержит "
                + ", ".join(
                    f"{name or '<пусто>'}={count}"
                    for name, count in variants_seen.items()
                )
                + "."
            )
        if len([value for value in commits if value]) > 1:
            checks.append(
                f"{variant}: несколько commit в журнале: "
                + ", ".join(commits)
                + "."
            )
        if commits and not any(commits):
            problems.append(f"{variant}: `git_commit` не заполнен.")
        bad_profit = sum(
            1 for row in info["exit_rows"] if _num(row.get("profit")) is None
        )
        if bad_profit:
            problems.append(
                f"{variant}: {bad_profit} закрытий без числового `profit`."
            )
        no_reason = sum(
            1 for row in info["exit_rows"] if not str(row.get("exit_reason") or "").strip()
        )
        if no_reason:
            problems.append(f"{variant}: {no_reason} закрытий без `exit_reason`.")
        log_info = _log_info(ROOT / "data" / f"micro_{variant}.log", experiment)
        if log_info["experiment"] and log_info["experiment"] != experiment:
            critical.append(
                f"{variant}: в логе последний эксперимент `{log_info['experiment']}`, "
                f"а аудит запущен для `{experiment}` — вероятно, бот не перезапущен."
            )
        if variant in ("v3", "v5b"):
            try:
                log_text = (ROOT / "data" / f"micro_{variant}.log").read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                log_text = ""
            news_errors = log_text.count("новости недоступны")
            if news_errors:
                problems.append(
                    f"{variant}: новости не загружались {news_errors} раз — "
                    "входы V3/V5b могли блокироваться фильтром."
                )
    for variant in variants:
        rows = shadows.get(variant, [])
        bad = 0
        for row in rows:
            try:
                stamp = int(row.get("ts_msc") or 0)
            except (TypeError, ValueError):
                stamp = 0
            if stamp <= 0 or row.get("side") not in ("buy", "sell"):
                bad += 1
        if bad:
            problems.append(f"{variant}: {bad} некорректных строк в shadow-логе.")
    if not checks:
        checks.append("Несоответствий `variant` и смешанных commit не найдено.")
    report.extend(f"- {line}" for line in checks)
    report.append("")

    # --- итог ---
    report.append("## Итог")
    report.append("")
    if critical:
        report.append("**Критично, зачётный прогон запускать нельзя:**")
        report.append("")
        report.extend(f"- {line}" for line in critical)
        report.append("")
    if problems:
        report.append("**Замечания (проверить, но не всегда блокирует):**")
        report.append("")
        report.extend(f"- {line}" for line in problems)
        report.append("")
    if not critical and not problems:
        report.append("Критичных проблем не найдено. Можно запускать зачётный прогон.")
        report.append("")

    docs = ROOT / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    path = docs / f"audit_{experiment}.md"
    path.write_text("\n".join(report).strip() + "\n", encoding="utf-8")
    print(f"[audit] отчёт: {path}")
    print(f"[audit] критично: {len(critical)}, замечаний: {len(problems)}")
    for line in critical:
        print(f"[audit] КРИТИЧНО: {line}")
    for line in problems:
        print(f"[audit] замечание: {line}")
    return 0


def cli() -> int:
    parser = argparse.ArgumentParser(
        description="GoldBot: forward-анализ shadow-логов и журналов"
    )
    parser.add_argument("--experiment-id", default=None)
    parser.add_argument(
        "--variant",
        nargs="*",
        default=None,
        help="варианты (по умолчанию v1 v2 v3 v4 v5a v5b)",
    )
    parser.add_argument(
        "--control",
        default=None,
        help="контроль для сравнения (по умолчанию v2→v5a, v3→v5b)",
    )
    parser.add_argument(
        "--filters",
        action="store_true",
        help="задача 6: офлайн-фильтры (спред, ATR M1, новости) на shadow-данных",
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        help="аудит пробного дня: журналы, shadow, тики, gaps.log",
    )
    args = parser.parse_args()
    if args.audit:
        return audit(args)
    if args.filters:
        return filter_study(args)
    return analyze(args)


if __name__ == "__main__":
    raise SystemExit(cli())
