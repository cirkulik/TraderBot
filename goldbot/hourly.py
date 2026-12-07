"""Отчёт по уровням: текст, картинка, отправка в Telegram."""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd

from . import i18n
from .config import ROOT
from .zones import build_report

CHART_KEEP_DAYS = 7


def build_text(
    report: dict,
    lang: str = i18n.DEFAULT_LANG,
    server_offset: float = 2.0,
) -> str:
    """Собирает сообщение по данным отчёта."""
    def t(key: str) -> str:
        return i18n.hourly_text(lang, key)

    stamp = report["time"] + pd.Timedelta(
        hours=i18n.time_shift_hours(lang, server_offset)
    )
    bias = report["bias"]
    bias_key = {"SELL": "bias_sell", "BUY": "bias_buy"}.get(bias, "bias_flat")
    plan_key = {"SELL": "plan_sell", "BUY": "plan_buy"}.get(bias, "plan_flat")

    lines = [
        t("title").format(hours=report["hours"]),
        t("stamp").format(
            day=stamp.strftime("%d.%m"),
            time=stamp.strftime("%H:%M"),
            price=f"{report['price']:.2f}",
        ),
        "",
        t(bias_key),
        t(plan_key),
        "",
        t("range").format(
            low=f"{report['low']:.2f}",
            high=f"{report['high']:.2f}",
            span=f"{report['high'] - report['low']:.2f}",
        ),
        t("change").format(
            change=f"{report['change']:+.2f}",
            pct=f"{report['change_pct']:+.2f}",
        ),
        "",
    ]

    price = report["price"]
    atr_value = float(report.get("atr") or 0.0)

    def zone_line(zone, mark: str = "") -> str:
        signed = zone.low - price if zone.side == "sell" else zone.high - price
        dist_atr = abs(signed) / atr_value if atr_value > 0 else 0.0
        return t("zone").format(
            low=f"{zone.low:.2f}",
            high=f"{zone.high:.2f}",
            strength=t(zone.strength),
            touches=zone.touches,
            dist=f"{signed:+.1f}",
            dist_atr=f"{dist_atr:.1f}",
        ) + mark

    sells = [z for z in report["zones"] if z.side == "sell"]
    buys = [z for z in report["zones"] if z.side == "buy"]
    nearest_sell = report["nearest_sell"]

    if sells:
        lines.append(t("zones_sell"))
        for zone in sorted(sells, key=lambda z: z.price, reverse=True):
            mark = t("decision") if nearest_sell is not None and zone is nearest_sell else ""
            lines.append(zone_line(zone, mark))
        lines.append("")

    if buys:
        lines.append(t("zones_buy"))
        for zone in sorted(buys, key=lambda z: z.price):
            lines.append(zone_line(zone))
        lines.append("")

    if not sells and not buys:
        lines.append(t("zones_none"))
        lines.append("")

    if nearest_sell is not None:
        lines.append(
            t("nearest_up").format(
                low=f"{nearest_sell.low:.2f}",
                high=f"{nearest_sell.high:.2f}",
                dist=f"{nearest_sell.low - price:+.2f}",
            )
        )
    nearest_buy = report["nearest_buy"]
    if nearest_buy is not None:
        lines.append(
            t("nearest_down").format(
                low=f"{nearest_buy.low:.2f}",
                high=f"{nearest_buy.high:.2f}",
                dist=f"{nearest_buy.high - price:+.2f}",
            )
        )

    trends = report["trends"]
    lines.append("")
    lines.append(
        t("trend").format(
            m5=t(trends.get("M5", "flat")),
            m15=t(trends.get("M15", "flat")),
            h1=t(trends.get("H1", "flat")),
        )
    )
    lines.append(
        t("footer").format(atr=f"{report['atr']:.2f}", adx=f"{report['adx_m15']:.1f}")
    )
    lines.append(t("note"))
    return "\n".join(lines)


def _cleanup_charts(out_dir: Path, keep_days: int = CHART_KEEP_DAYS) -> None:
    """Убирает старые картинки: при отправке каждые 30 минут их копится много."""
    deadline = time.time() - keep_days * 86400
    for pattern in ("hourly_*.png", "daily_*.png"):
        try:
            files = list(out_dir.glob(pattern))
        except OSError:
            continue
        for file in files:
            try:
                if file.stat().st_mtime < deadline:
                    file.unlink()
            except OSError:
                continue


def _chart(
    report: dict,
    lang: str,
    df: pd.DataFrame,
    chart_dir: str | Path | None,
    with_chart: bool,
    *,
    title: str = "GOLD M5",
    prefix: str = "hourly",
    interval: int | None = None,
    server_offset: float = 2.0,
) -> Path | None:
    if not with_chart:
        return None
    try:
        from .chart import render_chart

        out_dir = Path(chart_dir) if chart_dir else ROOT / "data" / "charts"
        suffix = f"_{interval}" if interval is not None else ""
        name = f"{prefix}_{report['time']:%Y%m%d_%H%M}_{lang}{suffix}.png"
        image_path = render_chart(
            df,
            report,
            out_dir / name,
            lang=lang,
            title=title,
            server_offset=server_offset,
        )
        _cleanup_charts(out_dir)
        return image_path
    except Exception as exc:  # noqa: BLE001 - картинка не должна ломать отчёт
        print(f"[hourly] картинка не построена: {exc}")
        return None


def _prepare(
    report: dict,
    lang: str,
    df: pd.DataFrame,
    chart_dir: str | Path | None,
    with_chart: bool,
    *,
    title: str = "GOLD M5",
    prefix: str = "hourly",
    text: str | None = None,
    server_offset: float = 2.0,
) -> tuple[str, Path | None]:
    """Текст и картинка на одном языке."""
    body = (
        text
        if text is not None
        else build_text(report, lang, server_offset=server_offset)
    )
    image_path = _chart(
        report,
        lang,
        df,
        chart_dir,
        with_chart,
        title=title,
        prefix=prefix,
        server_offset=server_offset,
    )
    return body, image_path


def _deliver(
    bot,
    recipients: list[tuple[str, str, int]],
    texts: dict[tuple[str, int], str],
    images: dict[tuple[str, int], Path | None],
    *,
    label: str | None = None,
) -> int:
    sent = 0
    for chat_id, user_lang, interval in recipients:
        text = texts[(user_lang, interval)]
        image_path = images.get((user_lang, interval))
        if image_path and image_path.exists():
            ok = bot.send_photo(chat_id, image_path, caption=text)
        else:
            ok = bot.send(chat_id, text)
        sent += 1 if ok else 0
        name = label or f"{interval}м"
        print(f"[hourly] {chat_id} ({user_lang}, {name}): {'ok' if ok else 'ошибка'}")
    print(f"[hourly] отправлено {sent} из {len(recipients)}")
    return sent


def send_report(
    cfg: dict,
    df: pd.DataFrame,
    lang: str = i18n.DEFAULT_LANG,
    hours: int = 24,
    telegram: bool = True,
    chart_dir: str | Path | None = None,
    with_chart: bool = True,
    to: str = "all",
    due: set[int] | None = None,
    server_offset: float = 2.0,
) -> dict:
    """Считает отчёт и отправляет.

    `to="all"` — каждому на его языке; `due` — какие интервалы отправляются
    сейчас (30/60), остальным получателям сообщение не идёт.
    """
    hourly_cfg = cfg.get("hourly", {}) or {}
    report = build_report(
        df,
        hours=hours,
        per_side=int(hourly_cfg.get("zone_per_side", 4)),
        zone_hours=int(hourly_cfg.get("zone_hours", 12)),
        max_dist_atr=float(hourly_cfg.get("zone_max_distance_atr", 2.5)),
        max_dist_usd=float(hourly_cfg.get("zone_max_distance_usd", 15.0)),
        min_dist_atr=float(hourly_cfg.get("zone_min_distance_atr", 0.15)),
        max_age_hours=float(hourly_cfg.get("zone_max_age_hours", 12.0)),
        zone_range_atr=float(hourly_cfg.get("zone_range_atr", 0.2)),
        broken_atr=float(hourly_cfg.get("zone_broken_atr", 0.2)),
        min_touches=int(hourly_cfg.get("zone_min_touches", 2)),
    )
    configured = hourly_cfg.get("intervals") or [60]
    default_interval = max(int(value) for value in (due or configured))

    def text_for(user_lang: str, interval: int) -> str:
        return build_text(report, user_lang, server_offset=server_offset)

    def chart_for(user_lang: str, interval: int) -> Path | None:
        return _chart(
            report,
            user_lang,
            df,
            chart_dir,
            with_chart,
            interval=interval,
            server_offset=server_offset,
        )

    if not telegram:
        print(text_for(lang, default_interval))
        image_path = chart_for(lang, default_interval)
        if image_path:
            print(f"\n[картинка] {image_path}")
        return report

    from .telegram import TelegramBot

    bot = TelegramBot.from_config(cfg)
    if not bot.enabled:
        print("[hourly] Telegram выключен")
        print(text_for(lang, default_interval))
        return report

    if to == "admin":
        recipients = (
            [(bot.admin_chat_id, lang, default_interval)] if bot.admin_chat_id else []
        )
    else:
        recipients = bot.report_recipients(due)
        if not recipients and bot.admin_chat_id and due is None:
            recipients = [(bot.admin_chat_id, lang, default_interval)]

    if not recipients:
        print("[hourly] нет получателей")
        return report

    keys = {(user_lang, interval) for _, user_lang, interval in recipients}
    texts = {key: text_for(*key) for key in keys}
    images = {key: chart_for(*key) for key in keys}
    _deliver(bot, recipients, texts, images)
    return report


def _zone_result(window: pd.DataFrame, zone, atr_value: float) -> str:
    """Как отработала зона после последнего касания: held / broken / пусто."""
    if atr_value <= 0 or window.empty:
        return ""
    tol = 0.2 * atr_value
    after = window[window["time"] >= zone.last_touch]
    if after.empty:
        return ""
    if zone.side == "sell":
        if bool((after["close"] > zone.price + tol).any()):
            return "broken"
        if float(after["close"].min()) <= zone.price - 0.4 * atr_value:
            return "held"
    else:
        if bool((after["close"] < zone.price - tol).any()):
            return "broken"
        if float(after["close"].max()) >= zone.price + 0.4 * atr_value:
            return "held"
    return ""


def daily_picks(report: dict, df: pd.DataFrame) -> list[dict]:
    """Сильные и сильнейшие зоны дня с результатом отработки."""
    window = df[df["time"] >= report["time"] - pd.Timedelta(hours=report["hours"])]
    zones = [z for z in report["zones"] if z.strength in ("strong", "strongest")]
    zones.sort(key=lambda z: (z.strength == "strongest", z.touches), reverse=True)
    return [{"zone": z, "result": _zone_result(window, z, report["atr"])} for z in zones]


def build_daily_text(
    report: dict,
    picks: list[dict],
    lang: str = i18n.DEFAULT_LANG,
    server_offset: float = 2.0,
) -> str:
    """Итоги дня: только сильные зоны, что с ними стало."""
    def t(key: str) -> str:
        return i18n.hourly_text(lang, key)

    stamp = report["time"] + pd.Timedelta(
        hours=i18n.time_shift_hours(lang, server_offset)
    )
    lines = [
        t("daily_title"),
        t("stamp").format(
            day=stamp.strftime("%d.%m"),
            time=stamp.strftime("%H:%M"),
            price=f"{report['price']:.2f}",
        ),
        t("range").format(
            low=f"{report['low']:.2f}",
            high=f"{report['high']:.2f}",
            span=f"{report['high'] - report['low']:.2f}",
        ),
        t("change").format(
            change=f"{report['change']:+.2f}",
            pct=f"{report['change_pct']:+.2f}",
        ),
        "",
    ]

    if picks:
        lines.append(t("daily_zones"))
        held = broken = 0
        for item in picks:
            zone = item["zone"]
            result = item["result"]
            held += 1 if result == "held" else 0
            broken += 1 if result == "broken" else 0
            result_key = {"held": "daily_held", "broken": "daily_broken"}.get(
                result, "daily_unknown"
            )
            lines.append(
                t("daily_zone").format(
                    low=f"{zone.low:.2f}",
                    high=f"{zone.high:.2f}",
                    strength=t(zone.strength),
                    touches=zone.touches,
                    result=t(result_key),
                )
            )
        lines.append("")
        lines.append(t("daily_summary").format(held=held, broken=broken))
    else:
        lines.append(t("daily_none"))

    bias = report["bias"]
    bias_key = {"SELL": "bias_sell", "BUY": "bias_buy"}.get(bias, "bias_flat")
    lines.append("")
    lines.append(t(bias_key))
    lines.append(t("note"))
    return "\n".join(lines)


def send_daily(
    cfg: dict,
    df: pd.DataFrame,
    lang: str = i18n.DEFAULT_LANG,
    hours: int = 24,
    telegram: bool = True,
    chart_dir: str | Path | None = None,
    with_chart: bool = True,
    to: str = "all",
    per_side: int = 4,
    server_offset: float = 2.0,
) -> dict:
    """Итоги дня по сильным зонам. По умолчанию всем активным получателям."""
    report = build_report(
        df,
        hours=hours,
        per_side=per_side,
        zone_hours=hours,
        max_age_hours=hours,
    )
    picks = daily_picks(report, df)
    chart_report = dict(report)
    chart_report["zones"] = [item["zone"] for item in picks] or report["zones"]

    def prepare(user_lang: str) -> tuple[str, Path | None]:
        return _prepare(
            chart_report,
            user_lang,
            df,
            chart_dir,
            with_chart,
            title=i18n.hourly_text(user_lang, "daily_chart_title"),
            prefix="daily",
            text=build_daily_text(
                chart_report, picks, user_lang, server_offset=server_offset
            ),
            server_offset=server_offset,
        )

    if not telegram:
        text, image_path = prepare(lang)
        print(text)
        if image_path:
            print(f"\n[картинка] {image_path}")
        return report

    from .telegram import TelegramBot

    bot = TelegramBot.from_config(cfg)
    if not bot.enabled:
        print("[hourly] Telegram выключен")
        print(build_daily_text(report, picks, lang))
        return report

    if to == "admin" and bot.admin_chat_id:
        recipients = [(bot.admin_chat_id, lang, 0)]
    else:
        recipients = [
            (chat_id, user_lang, 0) for chat_id, user_lang, _ in bot.report_recipients()
        ]
    if not recipients:
        print("[hourly] нет получателей")
        return report

    langs = {user_lang for _, user_lang, _ in recipients}
    prepared = {user_lang: prepare(user_lang) for user_lang in langs}
    texts = {(user_lang, 0): value[0] for user_lang, value in prepared.items()}
    images = {(user_lang, 0): value[1] for user_lang, value in prepared.items()}
    _deliver(bot, recipients, texts, images, label="day")
    return report
