"""Микро-скальпер: рыночные входы на коротком импульсе, крошечные SL/TP.

Запуск (отдельное окно, рядом с остальными процессами):
    python run_micro.py --once --dry-run   # один проход, ничего не отправляя
    python run_micro.py --loop             # рабочий цикл
    python run_micro.py --loop --no-telegram
    python run_micro.py --once --force     # даже если micro.enabled = false

Счёт: берётся из data/account.json или из терминала MT5. Можно задать явно:
    python run_micro.py --loop --login 12345678 --server MetaQuotes-Demo

По умолчанию процесс работает только на демо-счёте. Реальный счёт требует
`micro.allow_live = true` в config.json. Свой magic (770003) — сделки
исполнителя (770001) и H1-скальпера (770002) не трогаются.

Настройки — в блоке `micro` config.json. Лот можно задать фиксированным
(`lot`) или от баланса (`lot_per_100_usd`): 0.005 → 0.01 на 100 $ и
0.05 на 1000 $.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from goldbot.config import load_config
from goldbot.data import connect, forget_account
from goldbot.micro import MicroScalper

# V1: адаптивный вход по импульсу и диапазону M1. Пресет фиксирует параметры,
# чтобы вариант не зависел от правок в config.json во время A/B-теста.
V1_PRESET = {
    "variant": "v1",
    "entry_mode": "adaptive",
    "magic": 770003,
    "trigger_points": 20,
    "sl_offset_points": 70,
    "momentum_seconds": 3.0,
    "momentum_min_points": 6,
    "momentum_max_points": 60,
    "regime_timeframe": "M1",
    "regime_minutes": 15,
    "regime_min_range_points": 40,
    "regime_max_range_points": 2500,
    "trend_filter": True,
    "trend_ema_period": 20,
    "trend_slope_bars": 5,
    "bracket_ttl_seconds": 30,
    "max_bar_range_points": 250,
    "fast_move_seconds": 10,
    "fast_move_max_points": 400,
    "cancel_stale_orders": True,
    "be_trigger_points": 60,
    "be_buffer_points": 5,
    "trail_start_points": 80,
    "trail_points": 50,
    "fade_points": 0,
    "max_profit_points": 0,
    "stall_seconds": 60,
    "stall_min_points": 10,
    "max_hold_seconds": 120,
    "cooldown_seconds": 15,
    "cooldown_after_loss_seconds": 60,
    "max_consecutive_losses": 3,
    "loss_streak_pause_minutes": 15,
    "news_filter": False,
    "max_spread_points": 18,
    "daily_loss_limit_usd": 0.0,
    "daily_profit_target_usd": 0.0,
    "state_path": "data/micro_v1_state.json",
    "journal_path": "data/micro_v1.csv",
    "log_path": "data/micro_v1.log",
}

# V3: направление по EMA на M5 + новостной фильтр. Позиция закрывается перед
# важной новостью (High/Medium) и не открывается ±15 минут вокруг неё.
V3_PRESET = {
    "variant": "v3",
    "entry_mode": "adaptive",
    "magic": 770005,
    "trigger_points": 30,
    "sl_offset_points": 70,
    "be_trigger_points": 50,
    "be_buffer_points": 5,
    "trail_start_points": 60,
    "trail_points": 50,
    "fade_points": 0,
    "stall_seconds": 180,
    "stall_min_points": 10,
    "cooldown_seconds": 300,
    "cooldown_after_loss_seconds": 300,
    "max_consecutive_losses": 3,
    "loss_streak_pause_minutes": 15,
    "bracket_ttl_seconds": 60,
    "max_spread_points": 18,
    "momentum_min_points": 8,
    "momentum_max_points": 200,
    "regime_timeframe": "M5",
    "regime_minutes": 12,
    "regime_min_range_points": 80,
    "regime_max_range_points": 3000,
    "trend_ema_period": 20,
    "trend_slope_bars": 3,
    "news_filter": True,
    "news_impact": ["High", "Medium"],
    "news_currencies": ["USD"],
    "news_before_minutes": 15,
    "news_after_minutes": 15,
    "news_flatten_minutes": 2,
    "news_refresh_seconds": 1800,
    "state_path": "data/micro_v3_state.json",
    "journal_path": "data/micro_v3.csv",
    "log_path": "data/micro_v3.log",
}

# V4: пробой сжатия M1. Ждём, когда 5 последних закрытых баров сжались
# относительно предыдущих 5, и ставим Stop за границу диапазона. В отличие
# от V1 не входим по одному тиковому импульсу, а ждём структурный пробой.
V4_PRESET = {
    "variant": "v4",
    "entry_mode": "breakout",
    "magic": 770006,
    "breakout_bars": 5,
    "breakout_buffer_points": 5,
    "breakout_sl_points": 160,
    "breakout_min_range_points": 40,
    "breakout_max_range_points": 150,
    "breakout_max_distance_points": 60,
    "breakout_squeeze_ratio": 0.9,
    "breakout_momentum_min_points": 3,
    "breakout_momentum_max_points": 40,
    "regime_timeframe": "M1",
    "regime_minutes": 15,
    "regime_min_range_points": 30,
    "regime_max_range_points": 2500,
    "regime_refresh_seconds": 2,
    "trend_filter": True,
    "trend_ema_period": 20,
    "trend_slope_bars": 3,
    "bracket_ttl_seconds": 20,
    "max_bar_range_points": 150,
    "fast_move_seconds": 10,
    "fast_move_max_points": 300,
    "cancel_stale_orders": True,
    "be_trigger_points": 60,
    "be_buffer_points": 5,
    "trail_start_points": 70,
    "trail_points": 45,
    "fade_points": 0,
    "stall_seconds": 60,
    "stall_min_points": 10,
    "max_hold_seconds": 180,
    "cooldown_seconds": 30,
    "cooldown_after_loss_seconds": 90,
    "max_consecutive_losses": 3,
    "loss_streak_pause_minutes": 15,
    "news_filter": False,
    "max_spread_points": 18,
    "state_path": "data/micro_v4_state.json",
    "journal_path": "data/micro_v4.csv",
    "log_path": "data/micro_v4.log",
}


def _control_preset(base: dict, magic: int, like: str, variant: str) -> dict:
    """V5: копия образца, но входы случайные (сторона и момент)."""
    preset = dict(base)
    preset.update(
        {
            "variant": variant,
            "entry_mode": "random",
            "magic": magic,
            "random_like": like,
            "random_style": "limit" if like == "v2" else "stop",
            "state_path": f"data/micro_{variant}_state.json",
            "journal_path": f"data/micro_{variant}.csv",
            "log_path": f"data/micro_{variant}.log",
            "shadow_path": f"data/shadow_{variant}.csv",
        }
    )
    return preset


# V5b — контроль V3 (Stop + новости). V2/V5a выведены из эксперимента 10.12.
V5B_PRESET = _control_preset(V3_PRESET, 770008, "v3", "v5b")

# V6 — копия V3 по входу/фильтрам, но с фиксированными выходами:
# SL 100 пт, TP 150 пт (1.5R), без BE/трейла/«без прогресса», hold 300 с.
# Отдельный эксперимент `fixed-20261210`, отдельные magic/файлы/счёт.
V6_PRESET = dict(V3_PRESET)
V6_PRESET.update(
    {
        "variant": "v6",
        "magic": 770009,
        "be_trigger_points": 0,
        "trail_start_points": 0,
        "trail_points": 0,
        "max_profit_points": 150,
        "stall_seconds": 0,
        "max_hold_seconds": 300,
        "experiment_id": "fixed-20261210",
        "state_path": "data/micro_v6_state.json",
        "journal_path": "data/micro_v6.csv",
        "log_path": "data/micro_v6.log",
    }
)

# V6b — случайный контроль V6 с теми же фиксированными выходами.
V6B_PRESET = _control_preset(V6_PRESET, 770010, "v3", "v6b")
V6B_PRESET.update(
    {
        # v3 даёт ~3.15 входа/ч, но случайный планировщик реализует лишь
        # ~35-40% попыток (позиция открыта / кулдаун / новости / спред).
        # Поэтому ставим 8/ч, чтобы фактически вышло ~3/ч — как у v6.
        "random_rate_per_hour": 8.0,
        "random_seed": 109,
    }
)

# V7 — это V3 без изменений, но новые входы разрешены только в выбранные
# часы (серверное время, UTC+2). Часы выбраны по разбору 08-11.12:
# 01, 05, 07, 09, 11, 22. Внимание: это in-sample выбор часов — вперёд
# проверяем отдельно, на новых днях, против v7b (случайный контроль в тех же
# часах). Отдельный experiment_id, magic, файлы и счёт.
V7_HOURS = [1, 5, 7, 9, 11, 22]
V7_PRESET = dict(V3_PRESET)
V7_PRESET.update(
    {
        "variant": "v7",
        "magic": 770011,
        # skip_hours — всё, кроме разрешённых часов
        "skip_hours": [h for h in range(24) if h not in V7_HOURS],
        "experiment_id": "hours-20261211",
        "state_path": "data/micro_v7_state.json",
        "journal_path": "data/micro_v7.csv",
        "log_path": "data/micro_v7.log",
    }
)

# V7b — случайный контроль V7 в тех же разрешённых часах.
V7B_PRESET = _control_preset(V7_PRESET, 770012, "v3", "v7b")
V7B_PRESET.update(
    {
        "random_rate_per_hour": 8.0,
        "random_seed": 211,
    }
)


def cli() -> int:
    parser = argparse.ArgumentParser(
        description="Микро-скальпер GoldBot: импульс у середины M1, малый стоп"
    )
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    parser.add_argument("--loop", action="store_true", help="работать постоянно")
    parser.add_argument(
        "--variant",
        choices=["v1", "v3", "v4", "v5b", "v6", "v6b", "v7", "v7b"],
        default=None,
        help=(
            "v1 = импульс; v3 = M5+новости; v4 = пробой сжатия; "
            "v5b = случайный контроль V3; v6 = V3 с фикс. выходами; "
            "v6b = случайный контроль V6; v7 = V3 только в часы 01/05/07/09/11/22; "
            "v7b = случайный контроль V7"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="только показывать, что бот хотел бы сделать",
    )
    parser.add_argument(
        "--no-telegram", action="store_true", help="не присылать уведомления админу"
    )
    parser.add_argument("--force", action="store_true", help="игнорировать enabled=false")
    parser.add_argument("--config", default=None, help="путь к config.json")
    parser.add_argument("--login", default=None, help="логин MT5")
    parser.add_argument("--password", default=None, help="пароль MT5")
    parser.add_argument("--server", default=None, help="сервер MT5")
    parser.add_argument("--terminal", default=None, help="путь к terminal64.exe")
    parser.add_argument(
        "--sim-spread",
        type=float,
        default=None,
        help="искусственный спред в пунктах для dry-run (например 34)",
    )
    parser.add_argument(
        "--sim-entry-slip",
        type=float,
        default=None,
        help="искусственное проскальзывание на входе в пунктах",
    )
    parser.add_argument(
        "--sim-exit-slip",
        type=float,
        default=None,
        help="искусственное проскальзывание на выходе в пунктах",
    )
    parser.add_argument(
        "--sim-delay-ms",
        type=int,
        default=None,
        help="искусственная задержка исполнения в миллисекундах",
    )
    parser.add_argument(
        "--sim-commission",
        type=float,
        default=None,
        help="комиссия в $ за сделку для dry-run (например 0.05)",
    )
    parser.add_argument(
        "--max-spread",
        type=float,
        default=None,
        help="переопределить micro.max_spread_points на этот запуск",
    )
    parser.add_argument(
        "--entry-mode",
        choices=["bracket", "adaptive", "limit", "breakout", "random"],
        default=None,
        help="переопределить micro.entry_mode",
    )
    parser.add_argument(
        "--like",
        choices=["v3"],
        default=None,
        help="для random: какой образец копировать (v3 — Stop+новости)",
    )
    parser.add_argument(
        "--rate-per-hour",
        type=float,
        default=None,
        help="для random: входов в час (0 — взять из shadow-лога образца)",
    )
    parser.add_argument(
        "--seed", type=int, default=None, help="для random: seed генератора"
    )
    parser.add_argument(
        "--experiment-id",
        default=None,
        help="общий id эксперимента (по умолчанию дата YYYYMMDD)",
    )
    parser.add_argument(
        "--no-shadow",
        action="store_true",
        help="не писать shadow-лог сигналов",
    )
    parser.add_argument(
        "--reset-day",
        action="store_true",
        help="сбросить дневной стоп/цель и паузу серии убытков",
    )
    parser.add_argument(
        "--no-saved-account",
        action="store_true",
        help="не использовать data/account.json: взять счёт, в который залогинен терминал",
    )
    parser.add_argument(
        "--forget", action="store_true", help="забыть сохранённый счёт MT5"
    )
    args = parser.parse_args()

    if args.once and args.loop:
        parser.error("нельзя одновременно --once и --loop")
    if not args.once and not args.loop:
        parser.error("укажите --once или --loop")

    cfg = load_config(args.config)
    if args.variant == "v1":
        cfg.setdefault("micro", {}).update(V1_PRESET)
    elif args.variant == "v3":
        cfg.setdefault("micro", {}).update(V3_PRESET)
    elif args.variant == "v4":
        cfg.setdefault("micro", {}).update(V4_PRESET)
    elif args.variant == "v5b":
        cfg.setdefault("micro", {}).update(V5B_PRESET)
    elif args.variant == "v6":
        cfg.setdefault("micro", {}).update(V6_PRESET)
    elif args.variant == "v6b":
        cfg.setdefault("micro", {}).update(V6B_PRESET)
    elif args.variant == "v7":
        cfg.setdefault("micro", {}).update(V7_PRESET)
    elif args.variant == "v7b":
        cfg.setdefault("micro", {}).update(V7B_PRESET)

    if args.like:
        cfg.setdefault("micro", {})["random_like"] = args.like
        cfg["micro"]["random_style"] = "limit" if args.like == "v2" else "stop"
    if args.rate_per_hour is not None:
        cfg.setdefault("micro", {})["random_rate_per_hour"] = args.rate_per_hour
    if args.seed is not None:
        cfg.setdefault("micro", {})["random_seed"] = args.seed
    if args.experiment_id:
        cfg.setdefault("micro", {})["experiment_id"] = args.experiment_id
    else:
        cfg.setdefault("micro", {}).setdefault(
            "experiment_id", datetime.now().strftime("%Y%m%d")
        )
    if args.no_shadow:
        cfg.setdefault("micro", {})["shadow_log"] = False
    mc = cfg.get("micro") or {}
    dry_run = bool(args.dry_run or mc.get("dry_run", True))

    sim_values = {
        "sim_spread_points": args.sim_spread,
        "sim_entry_slip_points": args.sim_entry_slip,
        "sim_exit_slip_points": args.sim_exit_slip,
        "sim_delay_ms": args.sim_delay_ms,
        "sim_commission_usd": args.sim_commission,
        "max_spread_points": args.max_spread,
    }
    sim_used = False
    for key, value in sim_values.items():
        if value is not None:
            cfg.setdefault("micro", {})[key] = value
            if key != "max_spread_points":
                sim_used = True
    if sim_used:
        # Имитация всегда paper: реальные ордера не отправляются.
        dry_run = True
    if args.entry_mode:
        cfg.setdefault("micro", {})["entry_mode"] = args.entry_mode

    if not mc.get("enabled") and not dry_run and not args.force:
        print("Микро-скальпер выключен: config.json → micro.enabled = false")
        print("Проверить без ордеров: python run_micro.py --once --dry-run")
        print("Включить: поставьте micro.enabled = true и перезапустите.")
        return 1

    if args.forget:
        removed = forget_account()
        print("Сохранённый счёт забыт." if removed else "Файл data/account.json не найден.")

    terminal = args.terminal or (cfg.get("execution") or {}).get("terminal_path") or None
    try:
        connect(
            path=terminal,
            login=args.login,
            password=args.password,
            server=args.server,
            use_saved=not args.no_saved_account,
        )
    except Exception as exc:  # noqa: BLE001 - показываем причину и выходим
        print(f"[micro] MT5: {exc}")
        return 2

    try:
        bot = MicroScalper(
            cfg,
            dry_run=dry_run,
            no_telegram=args.no_telegram,
            cfg_path=args.config,
        )
    except Exception as exc:  # noqa: BLE001 - например, реальный счёт без allow_live
        print(f"[micro] {exc}")
        return 3

    if args.reset_day:
        bot.reset_daily_guard()

    if args.once:
        bot.startup()
        bot.tick(force_status=True)
        return 0

    bot.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
