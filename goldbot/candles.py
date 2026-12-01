"""Свечи старших ТФ: агрегация M5 и сборка хаёв/лоу в уровни.

M5-бары сворачиваются в M30 / H1, затем хаи и лоу складываются в близкие
уровни. Модуль используется скальпером (по умолчанию точки выключены).
"""
from __future__ import annotations

import pandas as pd


def aggregate(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Сворачивает M5 в свечи нужного ТФ. Незакрытая последняя свеча отбрасывается."""
    if minutes <= 5:
        return df[["time", "open", "high", "low", "close"]].reset_index(drop=True)

    candles = (
        df.set_index("time")
        .resample(f"{minutes}min", label="left", closed="left")
        .agg({"open": "first", "high": "max", "low": "min", "close": "last"})
        .dropna(subset=["open"])
        .reset_index()
    )
    last_bar = df["time"].iloc[-1]
    closed = candles["time"] + pd.Timedelta(minutes=minutes) <= last_bar + pd.Timedelta(minutes=5)
    return candles[closed].reset_index(drop=True)


def levels(rows: list[dict], price: float, cluster: float) -> list[dict]:
    """Собирает хаи и лоу в точки: близкие цены складываются в одну."""
    points: list[tuple[float, int]] = []
    for row in rows:
        points.append((row["high"], row["hi"]))
        points.append((row["low"], row["lo"]))
    points.sort(key=lambda item: item[0])

    clusters: list[dict] = []
    for value, touches in points:
        if clusters and value - clusters[-1]["price"] <= cluster:
            item = clusters[-1]
            item["touches"] += touches
            item["candles"] += 1
            item["price"] = (item["price"] + value) / 2
        else:
            clusters.append({"price": value, "touches": touches, "candles": 1})

    for item in clusters:
        item["side"] = "sell" if item["price"] > price else "buy"
    clusters.sort(key=lambda item: item["touches"], reverse=True)
    return clusters
