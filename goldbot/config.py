"""Конфигурация бота: значения по умолчанию + config.json + .env."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = ROOT / "config.json"
ENV_PATH = ROOT / ".env"
DATA_DIR = ROOT / "data"
REPORTS_DIR = ROOT / "reports"

DEFAULTS: dict[str, Any] = {
    "symbol": "XAUUSD",
    "timeframe": "M5",
    "max_spread_points": 30,
    "max_risk_price": 0.0,
    "strategy": {
        "atr_period": 14,
        "rsi_period": 14,
        "adx_period": 14,
        "cooldown_bars": 6,
        "max_signals_per_day": 8,
        "trail_atr": 0.0,
        "trail_start_r": 1.0,
        "setups": {
            "dip_london": {
                "enabled": True,
                "direction": "BUY",
                "session_start_hour": 9,
                "session_end_hour": 15,
                "session_label": "Лондонская сессия",
                "trigger": "drop",
                "drop_bars": 6,
                "drop_atr": 3.0,
                "sl_atr": 1.2,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 1.7,
                "rr": 1.0,
                "time_exit_bars": 24,
                "breakeven_at_r": 0.0,
            },
            "dip_late": {
                "enabled": True,
                "direction": "BUY",
                "session_start_hour": 11,
                "session_end_hour": 15,
                "session_label": "День Лондона",
                "trigger": "drop",
                "drop_bars": 6,
                "drop_atr": 2.75,
                "sl_atr": 1.2,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 1.7,
                "rr": 1.0,
                "time_exit_bars": 24,
                "breakeven_at_r": 0.0,
            },
            "sell_noon": {
                "enabled": True,
                "direction": "SELL",
                "session_start_hour": 12,
                "session_end_hour": 13,
                "session_label": "Дневной откат",
                "trigger": "clock",
                "enter_hour": 12,
                "enter_minute": 0,
                "sl_atr": 1.5,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 2.0,
                "rr": 1.0,
                "time_exit_bars": 6,
                "breakeven_at_r": 0.0,
            },
            "rsi_ny": {
                "enabled": True,
                "direction": "BUY",
                "session_start_hour": 15,
                "session_end_hour": 18,
                "session_label": "Нью-Йоркская сессия",
                "trigger": "rsi",
                "rsi_level": 30,
                "sl_atr": 1.0,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 1.5,
                "rr": 1.5,
                "time_exit_bars": 24,
                "breakeven_at_r": 1.0,
            },
            "stretch_ny": {
                "enabled": True,
                "direction": "BUY",
                "session_start_hour": 15,
                "session_end_hour": 18,
                "session_label": "Нью-Йоркская сессия",
                "trigger": "stretch",
                "ema_period": 50,
                "stretch_atr": 2.0,
                "sl_atr": 1.2,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 1.7,
                "rr": 1.0,
                "time_exit_bars": 24,
                "breakeven_at_r": 0.0,
            },
            "sell_break": {
                "enabled": True,
                "direction": "SELL",
                "session_start_hour": 12,
                "session_end_hour": 18,
                "session_label": "Вторая половина дня",
                "trigger": "breakout",
                "breakout_bars": 7,
                "breakout_buffer_atr": 0.0,
                "trend_filter": "ema",
                "sl_atr": 1.2,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 1.7,
                "rr": 1.0,
                "time_exit_bars": 24,
                "breakeven_at_r": 0.0,
            },
            "short_rally_london": {
                "enabled": False,
                "direction": "SELL",
                "session_start_hour": 10,
                "session_end_hour": 14,
                "session_label": "Лондонская сессия",
                "trigger": "drop",
                "drop_bars": 6,
                "drop_atr": 3.0,
                "sl_atr": 1.2,
                "sl_lookback": 3,
                "sl_buffer_atr": 0.1,
                "max_sl_atr": 1.7,
                "rr": 1.0,
                "time_exit_bars": 24,
                "breakeven_at_r": 0.0,
            },
        },
    },
    "backtest": {
        "spread_points": 13,
        "initial_balance": 1000.0,
        "commission_per_lot": 0.0,
        "reference_lot": 0.01,
    },
    "live": {
        "poll_seconds": 5,
        "history_bars": 600,
        "journal_path": "data/signals.csv",
    },
    "cross_market": {
        "enabled": False,
        "minutes": 15,
        "bars": 600,
        "series": {},
    },
    "execution": {
        "enabled": False,
        "allow_live": False,
        "symbol": "",
        "lot": 0.01,
        "magic": 770001,
        "server": "",
        "terminal_path": "",
        "max_positions": 1,
        "max_signal_age_minutes": 3,
        "max_entry_slip_price": 1.0,
        "max_entry_slip_points": 100,
        "deviation_points": 20,
        "poll_seconds": 2,
        "state_path": "data/executor.csv",
        "log_path": "data/executor.log",
    },
    "scalper": {
        "enabled": True,
        "dry_run": False,
        "allow_live": False,
        "preset": "h1",
        "notify_trades": True,
        "symbol": "XAUUSD",
        "magic": 770002,
        "lot": 0.01,
        "refresh_seconds": 60,
        "poll_seconds": 1.0,
        "history_bars": 3000,
        "order_ttl_minutes": 480,
        "max_positions": 1,
        "max_pending_per_side": 2,
        "max_pending_total": 4,
        "pending_min_gap": 3.0,
        "cancel_pending_on_fill": "all",
        "max_levels_per_side": 2,
        "level_min_distance": 2.0,
        "level_max_distance": 80.0,
        "level_move_tolerance": 2.0,
        "pending_cancel_guard": 3.0,
        "sl_buffer": 1.0,
        "sl_atr_buffer": 1.0,
        "min_risk": 8.0,
        "max_risk": 34.0,
        "tp_r": 2.0,
        "tp_min_r": 2.0,
        "tp_max_r": 2.0,
        "tp_extend_at_r": 99.0,
        "be_r": 99.0,
        "be_buffer": 0.10,
        "trail_at_r": 99.0,
        "trail_atr": 1.5,
        "max_trade_minutes": 1440,
        "max_spread_points": 60,
        "min_score": 20,
        "min_touches": 3,
        "live_min_touches": 3,
        "point_candles": 8,
        "merge_points": 100,
        "touch_tol_points": 15,
        "touch_gap_points": 50,
        "zone_timeframe": "H1",
        "zone_hours": 0,
        "zone_bars": 241,
        "zone_per_side": 3,
        "zone_cluster_atr": 0.15,
        "zone_min_dist_atr": 0.05,
        "zone_min_touches": 3,
        "zone_min_strength": "strong",
        "use_points": False,
        "trend_filter": True,
        "bias_filter": False,
        "skip_hours": [],
        "skip_weekend": True,
        "max_margin_use": 0.80,
        "deviation_points": 20,
        "state_path": "data/scalper_state.json",
        "journal_path": "data/scalper.csv",
        "log_path": "data/scalper.log",
    },
    "micro": {
        "enabled": True,
        "dry_run": False,
        "allow_live": False,
        "symbol": "XAUUSD",
        "magic": 770003,
        "lot": 0.01,
        "lot_per_100_usd": 0.0,
        "max_lot": 1.0,
        "trigger_points": 25,
        "sl_offset_points": 25,
        "allow_buy": True,
        "allow_sell": True,
        "momentum_seconds": 3.0,
        "entry_mode": "adaptive",
        "momentum_min_points": 6,
        "momentum_max_points": 150,
        "regime_timeframe": "M1",
        "regime_minutes": 15,
        "regime_min_range_points": 40,
        "regime_max_range_points": 2500,
        "regime_refresh_seconds": 5,
        "trend_filter": True,
        "trend_ema_period": 20,
        "trend_slope_bars": 5,
        "bracket_ttl_seconds": 45,
        "limit_offset_points": 35,
        "limit_sl_points": 90,
        "limit_momentum_min_points": 0.0,
        "limit_momentum_max_points": 0.0,
        "max_bar_range_points": 0.0,
        "fast_move_seconds": 10.0,
        "fast_move_max_points": 0.0,
        "cancel_stale_orders": False,
        "breakout_bars": 5,
        "breakout_buffer_points": 5.0,
        "breakout_sl_points": 160.0,
        "breakout_min_range_points": 40.0,
        "breakout_max_range_points": 150.0,
        "breakout_max_distance_points": 60.0,
        "breakout_squeeze_ratio": 0.9,
        "breakout_momentum_min_points": 3.0,
        "breakout_momentum_max_points": 50.0,
        "news_filter": False,
        "news_impact": [
            "High",
            "Medium"
        ],
        "news_currencies": [
            "USD"
        ],
        "news_before_minutes": 15,
        "news_after_minutes": 15,
        "news_flatten_minutes": 2,
        "news_refresh_seconds": 1800,
        "sim_spread_points": 0.0,
        "sim_entry_slip_points": 0.0,
        "sim_exit_slip_points": 0.0,
        "sim_delay_ms": 0,
        "sim_commission_usd": 0.0,
        "be_trigger_points": 30,
        "be_buffer_points": 4,
        "trail_start_points": 40,
        "trail_points": 25,
        "fade_points": 24,
        "max_profit_points": 0,
        "max_hold_seconds": 14400,
        "stall_seconds": 120,
        "stall_min_points": 10,
        "poll_seconds": 0.25,
        "max_spread_points": 18,
        "max_trades_per_day": 0,
        "cooldown_seconds": 0,
        "cooldown_after_loss_seconds": 120,
        "daily_loss_limit_usd": 0.0,
        "daily_profit_target_usd": 0.0,
        "max_consecutive_losses": 3,
        "loss_streak_pause_minutes": 15,
        "skip_hours": [23, 0],
        "skip_weekend": True,
        "max_margin_use": 0.80,
        "deviation_points": 20,
        "notify_trades": False,
        "notify_startup": True,
        "status_seconds": 60,
        "skip_log_seconds": 30,
        "state_path": "data/micro_state.json",
        "journal_path": "data/micro.csv",
        "log_path": "data/micro.log",
    },
    "telegram": {
        "enabled": False,
        "token": "",
        "chat_id": "",
        "notify_startup": True,
        "skip_weekend": True,
        "weekend_tz": "Europe/Moscow",
        "timeout_seconds": 10,
        "db_path": "data/goldbot.db",
        "default_lang": "ru",
        "poll_commands": True,
    },
    "news": {
        "enabled": True,
        "time": "10:00",
        "tz": "Europe/Moscow",
        "impacts": ["High", "Medium", "Low"],
        "currencies": ["USD"],
        "max_events": 30,
        "skip_weekend": True,
        "pin": True,
        "channels": [],
        "send_admin": False,
        "exchange_block": True,
        "language": "az",
        "channel_languages": {},
        "log_path": "data/news.log",
        "state_path": "data/news_state.json",
        "cache_path": "data/news_cache.json",
        "cache_minutes": 30,
    },
    "hourly": {
        "lang": "az",
        "hours": 24,
        "minute": 1,
        "intervals": [30, 60],
        "chart": True,
        "to": "all",
        "skip_weekend": True,
        "tz": "Europe/Moscow",
        "zone_hours": 12,
        "zone_max_distance_atr": 0.0,
        "zone_max_distance_usd": 25.0,
        "zone_per_side": 4,
        "zone_min_distance_atr": 0.15,
        "zone_max_age_hours": 12.0,
        "zone_min_touches": 2,
        "zone_range_atr": 0.2,
        "zone_broken_atr": 0.2,
    },
    "daily": {
        "enabled": True,
        "time": "01:00",
        "utc_offset": 3,
        "hours": 24,
        "chart": True,
        "per_side": 6,
        "skip_weekend": True,
        "tz": "Europe/Moscow",
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_env_file(path: str | Path | None = None) -> dict[str, str]:
    """Читает .env в корне проекта: строки KEY=VALUE, # — комментарий.

    Без внешних зависимостей: файл маленький, формат простой.
    """
    file = Path(path) if path else ENV_PATH
    if not file.exists():
        return {}
    try:
        text = file.read_text(encoding="utf-8-sig")
    except OSError:
        return {}
    data: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            data[key] = value
    return data


def _env_value(name: str, env: dict[str, str]) -> str:
    """Переменная окружения важнее .env, .env важнее config.json."""
    return (os.environ.get(name) or env.get(name) or "").strip()


def _apply_env(cfg: dict, env: dict[str, str] | None = None) -> dict:
    """Подставляет секреты из окружения/.env вместо config.json.

    Так токен и chat_id можно не хранить в файле конфига вообще.
    """
    env = load_env_file() if env is None else env
    token = _env_value("TELEGRAM_TOKEN", env)
    chat_id = _env_value("TELEGRAM_CHAT_ID", env)
    terminal = _env_value("TERMINAL_PATH", env) or _env_value("MT5_TERMINAL", env)
    if token:
        cfg["telegram"]["token"] = token
        cfg["telegram"]["enabled"] = True
    if chat_id:
        cfg["telegram"]["chat_id"] = chat_id
        cfg["telegram"]["enabled"] = True
    if terminal:
        cfg["execution"]["terminal_path"] = terminal
    return cfg


def load_config(path: str | Path | None = None) -> dict:
    """Читает config.json, дополняет умолчаниями и секретами из .env."""
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    user_cfg: dict = {}
    if cfg_path.exists():
        with cfg_path.open("r", encoding="utf-8-sig") as fh:
            user_cfg = json.load(fh)
    return _apply_env(_deep_merge(DEFAULTS, user_cfg))


def save_config(cfg: dict, path: str | Path | None = None) -> Path:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    with cfg_path.open("w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    return cfg_path
