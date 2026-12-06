"""Оффлайн-анализ живого эксперимента (ТЗ 2026-12-06).

Вход: тики `data/ticks/XAUUSD_YYYYMMDD.csv.gz`, shadow-логи
`data/shadow_<variant>.csv`, журналы `data/micro_<variant>.csv`.
Выход: `docs/forward_<experiment_id>.md` и `docs/forward_<experiment_id>.csv`.

Считает forward-return и MFE/MAE сигналов по тикам, метрики сделок, разность
с контролем, bootstrap-ДИ и перестановочный тест. Ничего не торгует.

Запуск:
    py -3.13 analyze_forward.py --experiment-id 20261208
    py -3.13 analyze_forward.py --variant v2 --control v5a --experiment-id test
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from goldbot.config import ROOT

HORIZONS = (5, 10, 20, 30, 60, 120, 300)
CONTROL = {"v1": "", "v2": "v5a", "v3": "v5b", "v4": "", "v5a": "", "v5b": ""}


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


def _load_ticks(day: str) -> tuple[list[int], list[float]]:
    path = ROOT / "data" / "ticks" / f"XAUUSD_{day}.csv.gz"
    if not path.exists():
        return [], []
    meta = _read_meta(day)
    offset = int(meta.get("server_offset_hours") or 2)
    stamps: list[int] = []
    mids: list[float] = []
    import gzip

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
    return stamps, mids


class TickStore:
    def __init__(self) -> None:
        self._cache: dict[str, tuple[list[int], list[float]]] = {}

    def get(self, day: str) -> tuple[list[int], list[float]]:
        if day not in self._cache:
            self._cache[day] = _load_ticks(day)
        return self._cache[day]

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


def _read_shadow(path: Path) -> list[dict]:
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            return list(csv.DictReader(fh))
    except OSError:
        return []


def _read_trades(path: Path) -> list[dict]:
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
    except OSError:
        return []
    out = []
    for row in rows:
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
    return out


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


def analyze(args) -> int:
    experiment = args.experiment_id or datetime.now().strftime("%Y%m%d")
    variants = args.variant or ["v1", "v2", "v3", "v4", "v5a", "v5b"]
    store = TickStore()
    report: list[str] = []
    csv_rows: list[dict] = []
    trade_nets: dict[str, list[float]] = {}
    trade_rows: dict[str, list[dict]] = {}
    shadow_stats: dict[str, dict[int, list[float]]] = {}

    report.append(f"# Forward-анализ эксперимента `{experiment}`")
    report.append("")
    report.append(f"Дата отчёта: {datetime.now().strftime('%Y-%m-%d %H:%M')}.")
    report.append("")

    for variant in variants:
        shadow_path = ROOT / "data" / f"shadow_{variant}.csv"
        journal_path = ROOT / "data" / f"micro_{variant}.csv"
        shadow = _read_shadow(shadow_path)
        trades = _read_trades(journal_path)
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

    # --- forward-return shadow ---
    report.append("## Forward-return сигналов (пункты, до издержек)")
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
        "Это движение mid в сторону сигнала. Из него ещё нужно вычесть спред, "
        "комиссию 5 пт и слиппедж, чтобы получить net."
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
    for variant in variants:
        control = args.control or CONTROL.get(variant, "")
        if not control or control not in trade_nets or control == variant:
            continue
        a = trade_nets.get(variant, [])
        b = trade_nets.get(control, [])
        if not a or not b:
            continue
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
    args = parser.parse_args()
    return analyze(args)


if __name__ == "__main__":
    raise SystemExit(cli())
