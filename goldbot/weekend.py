"""Выходные: единая проверка для расписаний и Telegram.

По умолчанию выходные считаются по Europe/Moscow — в этом поясе заданы
расписания news/hourly/daily. Проверку можно отключить в конфиге
(`skip_weekend: false`) или задать свой пояс (`tz`/`weekend_tz`).
"""
from __future__ import annotations

from datetime import datetime

DEFAULT_TZ = "Europe/Moscow"


def _tz(name: str):
    """Часовой пояс: zoneinfo, а на Windows без tzdata — pytz."""
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 - pytz есть вместе с pandas
        import pytz

        return pytz.timezone(name)


def is_weekend(tz_name: str | None = None, now: datetime | None = None) -> bool:
    """True, если в указанном поясе сейчас суббота или воскресенье."""
    name = str(tz_name or DEFAULT_TZ)
    try:
        tz = _tz(name)
    except Exception:  # noqa: BLE001 - неизвестный пояс не должен ронять бота
        tz = _tz(DEFAULT_TZ)
    if now is None:
        current = datetime.now(tz)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=tz)
    else:
        current = now.astimezone(tz)
    return current.weekday() >= 5


def weekend_now(cfg: dict, section: str = "hourly", now: datetime | None = None) -> bool:
    """True, если для секции включён skip_weekend и сейчас выходной."""
    sc = (cfg.get(section, {}) or {}) if cfg else {}
    if not bool(sc.get("skip_weekend", True)):
        return False
    hourly = (cfg.get("hourly", {}) or {}) if cfg else {}
    tz_name = sc.get("tz") or hourly.get("tz") or DEFAULT_TZ
    return is_weekend(str(tz_name), now)
