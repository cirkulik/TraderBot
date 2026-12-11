"""Микро-скальпер: быстрые сделки, без TP, стоп ведётся за ценой.

Режимы входа (`micro.entry_mode`):

* `bracket` — старый: две отложки (Buy Stop сверху, Sell Stop снизу), какая
  первая сработает — та и открывает позицию, вторая снимается.
* `adaptive` — V1: одна Stop-заявка по импульсу за `momentum_seconds` и
  фильтру режима (диапазон M1, EMA-тренд, спред). Заявка живёт
  `bracket_ttl_seconds`, после чего пересматривается.
* `limit` — V2: Buy Limit ниже середины / Sell Limit выше. Вход на откате,
  чтобы не платить проскальзывание Stop-заявки.
* `breakout` — V4: пробой сжатия из последних `breakout_bars` M1-баров.
  Stop-заявка ставится за границу диапазона, но только если цена ещё не
  ушла далеко и диапазон сжался относительно предыдущего окна.

Общие предохранители от погони: `max_bar_range_points` (широкая последняя
свеча) и `fast_move_max_points` за `fast_move_seconds` (рывок). Если такой
фильтр сработал, висящая заявка снимается, а не заполняется по плохой цене.

Стоп-лосс у заявок стоит у середины или у границы диапазона. Тейк-профита нет:
бот сам ведёт позицию — переводит стоп в безубыток, затем трейлит и закрывает
по рынку, когда импульс выдохся, прибыль достаточная или вышло время.

После закрытия позиции бот снова ставит заявку. Дневной стоп/цель и пауза
после серии убытков задаются в конфиге и по умолчанию включены.

Отдельный процесс и свой magic (770003): не трогает исполнитель сигналов
(770001) и H1-скальпер (770002). По умолчанию только демо: реальный счёт
требует `micro.allow_live = true`.
"""
from __future__ import annotations

import csv
import json
import os
import random
import subprocess
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import MetaTrader5 as mt5

from .config import DEFAULT_CONFIG_PATH, ROOT
from .data import (
    ensure_symbol,
    get_account_info,
    get_rates,
    get_tick,
    server_utc_offset_hours,
)

MICRO_JOURNAL_COLUMNS = [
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
    # Расширение для живого эксперимента (ТЗ 2026-12-06).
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

SHADOW_COLUMNS = [
    "ts_msc",
    "variant",
    "experiment_id",
    "side",
    "mid",
    "bid",
    "ask",
    "spread",
    "trend_state",
    "regime_range",
    "momentum_points",
    "skip_reason",
]

RETRY_CODES = {
    10004,  # requote
    10006,  # rejected
    10007,  # canceled
    10020,  # price changed
    10021,  # price off
    10024,  # too many requests
    10026,  # server disables at
    10027,  # client disables at
}


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _git_commit() -> str:
    """Короткий SHA текущего коммита, если проект лежит в git-репозитории."""
    env = os.environ.get("GOLDBOT_GIT_COMMIT")
    if env:
        return env.strip()
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode == 0:
            return (result.stdout or "").strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


class MicroScalper:
    def __init__(
        self,
        cfg: dict,
        dry_run: bool = False,
        no_telegram: bool = False,
        cfg_path: str | Path | None = None,
    ) -> None:
        self.cfg = cfg
        sc = dict(cfg.get("micro") or {})
        self.cfg_path = Path(cfg_path) if cfg_path else DEFAULT_CONFIG_PATH

        self.dry_run = bool(dry_run or sc.get("dry_run", True))
        self.no_telegram = no_telegram
        self.symbol = str(sc.get("symbol") or cfg.get("symbol") or "XAUUSD")
        self.magic = int(sc.get("magic", 770003))
        self.variant = str(sc.get("variant") or "v1").strip().lower()
        self.experiment_id = str(
            sc.get("experiment_id")
            or os.environ.get("GOLDBOT_EXPERIMENT_ID")
            or f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{self.variant}"
        )
        self.git_commit = str(sc.get("git_commit") or _git_commit())

        # --- размер позиции ---
        self.lot = float(sc.get("lot", 0.01))
        # Если > 0, лот считается от баланса: balance / 100 * lot_per_100_usd.
        # 0.005 даёт 0.01 на 100 $ и 0.05 на 1000 $ (с округлением до шага).
        self.lot_per_100_usd = float(sc.get("lot_per_100_usd", 0.0))
        self.max_lot = float(sc.get("max_lot", 1.0))

        # --- две отложки вокруг цены ---
        self.trigger_points = max(1.0, float(sc.get("trigger_points", 25)))
        self.sl_offset_points = max(0.0, float(sc.get("sl_offset_points", 25)))
        self.allow_buy = bool(sc.get("allow_buy", True))
        self.allow_sell = bool(sc.get("allow_sell", True))
        self.momentum_seconds = max(1.0, float(sc.get("momentum_seconds", 3.0)))

        # --- адаптивный вход V1: без фиксированных часов ----------------------
        # bracket  — две отложки в обе стороны (старое поведение);
        # adaptive — одна отложка по импульсу и фильтру режима.
        self.entry_mode = str(sc.get("entry_mode", "bracket")).lower()
        if self.entry_mode not in (
            "bracket",
            "adaptive",
            "limit",
            "breakout",
            "random",
        ):
            self.entry_mode = "bracket"
        self.momentum_min_points = max(0.0, float(sc.get("momentum_min_points", 6.0)))
        self.momentum_max_points = max(
            self.momentum_min_points, float(sc.get("momentum_max_points", 150.0))
        )
        self.regime_timeframe = str(sc.get("regime_timeframe", "M1")).upper()
        self.regime_minutes = max(3, int(sc.get("regime_minutes", 15)))
        self.regime_min_range_points = max(
            0.0, float(sc.get("regime_min_range_points", 40.0))
        )
        self.regime_max_range_points = max(
            self.regime_min_range_points,
            float(sc.get("regime_max_range_points", 2500.0)),
        )
        self.regime_refresh_seconds = max(
            1.0, float(sc.get("regime_refresh_seconds", 5.0))
        )
        self.trend_filter = bool(sc.get("trend_filter", True))
        self.trend_ema_period = max(2, int(sc.get("trend_ema_period", 20)))
        self.trend_slope_bars = max(1, int(sc.get("trend_slope_bars", 5)))
        self.bracket_ttl_seconds = max(
            0.0, float(sc.get("bracket_ttl_seconds", 45.0))
        )
        # --- V2: лимитный вход (ждём откат, не платим проскальзывание Stop) ---
        self.limit_offset_points = max(
            1.0, float(sc.get("limit_offset_points", 35.0))
        )
        self.limit_sl_points = max(
            self.limit_offset_points,
            float(sc.get("limit_sl_points", 90.0)),
        )
        # Для лимита можно требовать импульс в сторону тренда в момент
        # выставления заявки: не ловим падающий нож, а ждём откат в движении.
        self.limit_momentum_min_points = max(
            0.0, float(sc.get("limit_momentum_min_points", 0.0))
        )
        self.limit_momentum_max_points = max(
            0.0, float(sc.get("limit_momentum_max_points", 0.0))
        )

        # --- общие фильтры против погони за ценой ---------------------------
        self.max_bar_range_points = max(
            0.0, float(sc.get("max_bar_range_points", 0.0))
        )
        self.fast_move_seconds = max(
            1.0, float(sc.get("fast_move_seconds", 10.0))
        )
        self.fast_move_max_points = max(
            0.0, float(sc.get("fast_move_max_points", 0.0))
        )
        # Снимать ли уже выставленную заявку, если фильтр внезапно запретил
        # вход (спред, широкий диапазон, рывок). Для V3 по умолчанию False,
        # чтобы не менять его поведение.
        self.cancel_stale_orders = bool(sc.get("cancel_stale_orders", False))

        # --- V4: пробой сжатия M1 -------------------------------------------
        self.breakout_bars = max(3, int(sc.get("breakout_bars", 5)))
        self.breakout_buffer_points = max(
            0.0, float(sc.get("breakout_buffer_points", 5.0))
        )
        self.breakout_sl_points = max(
            1.0, float(sc.get("breakout_sl_points", 120.0))
        )
        self.breakout_min_range_points = max(
            0.0, float(sc.get("breakout_min_range_points", 50.0))
        )
        self.breakout_max_range_points = max(
            0.0, float(sc.get("breakout_max_range_points", 120.0))
        )
        self.breakout_max_distance_points = max(
            1.0, float(sc.get("breakout_max_distance_points", 50.0))
        )
        self.breakout_squeeze_ratio = max(
            0.0, float(sc.get("breakout_squeeze_ratio", 0.8))
        )
        self.breakout_momentum_min_points = max(
            0.0, float(sc.get("breakout_momentum_min_points", 3.0))
        )
        self.breakout_momentum_max_points = max(
            0.0, float(sc.get("breakout_momentum_max_points", 50.0))
        )

        # --- V5: контроль случайными входами (ТЗ 2026-12-06) -----------------
        # random_like задаёт «образец»: v2 — лимитный вход, v3 — Stop по
        # импульсу с новостным фильтром. Все выходы/паузы/издержки — как у
        # образца, меняются только сторона и момент входа.
        self.random_like = str(sc.get("random_like") or "v2").strip().lower()
        if self.random_like not in ("v2", "v3"):
            self.random_like = "v2"
        self.random_style = str(sc.get("random_style") or "").lower()
        if self.random_style not in ("limit", "stop"):
            self.random_style = "limit" if self.random_like == "v2" else "stop"
        self.random_rate_per_hour = max(
            0.0, float(sc.get("random_rate_per_hour", 0.0))
        )
        self.random_seed = int(
            sc.get("random_seed")
            or (int(time.time() * 1000) % 2_147_483_647)
        )
        self._random_rng = random.Random(self.random_seed)
        self._next_random_ts = 0.0

        # --- новостной фильтр (V3) -------------------------------------------
        self.news_filter = bool(sc.get("news_filter", False))
        impacts = sc.get("news_impact") or ["High"]
        if isinstance(impacts, str):
            impacts = [impacts]
        self.news_impact = tuple(str(value).strip().title() for value in impacts)
        currencies = sc.get("news_currencies") or ["USD"]
        if isinstance(currencies, str):
            currencies = [currencies]
        self.news_currencies = tuple(
            str(value).strip().upper() for value in currencies
        )
        self.news_before_minutes = max(
            0.0, float(sc.get("news_before_minutes", 15.0))
        )
        self.news_after_minutes = max(
            0.0, float(sc.get("news_after_minutes", 15.0))
        )
        self.news_flatten_minutes = max(
            0.0, float(sc.get("news_flatten_minutes", 2.0))
        )
        self.news_refresh_seconds = max(
            60.0, float(sc.get("news_refresh_seconds", 1800.0))
        )

        # --- имитация реального исполнения (только dry-run/paper) ---
        self.sim_spread_points = max(0.0, float(sc.get("sim_spread_points", 0.0)))
        self.sim_entry_slip_points = max(
            0.0, float(sc.get("sim_entry_slip_points", 0.0))
        )
        self.sim_exit_slip_points = max(
            0.0, float(sc.get("sim_exit_slip_points", 0.0))
        )
        self.sim_delay_ms = max(0, int(sc.get("sim_delay_ms", 0)))
        self.sim_commission_usd = max(
            0.0, float(sc.get("sim_commission_usd", 0.0))
        )
        if self.sim_spread_points > 0 or self.sim_entry_slip_points > 0:
            # Имитация не должна случайно отправить реальные ордера.
            self.dry_run = True

        # --- умный выход (без TP) ---
        self.be_trigger_points = max(0.0, float(sc.get("be_trigger_points", 30)))
        self.be_buffer_points = max(0.0, float(sc.get("be_buffer_points", 4)))
        self.trail_start_points = max(0.0, float(sc.get("trail_start_points", 40)))
        self.trail_points = max(0.0, float(sc.get("trail_points", 25)))
        self.fade_points = max(0.0, float(sc.get("fade_points", 24)))
        self.max_profit_points = max(0.0, float(sc.get("max_profit_points", 0)))
        self.max_hold_seconds = max(0.0, float(sc.get("max_hold_seconds", 14400)))
        self.stall_seconds = max(0.0, float(sc.get("stall_seconds", 120)))
        self.stall_min_points = float(sc.get("stall_min_points", 10))

        # --- ограничения ---
        self.poll_seconds = max(0.05, float(sc.get("poll_seconds", 0.25)))
        self.max_spread_points = max(0.0, float(sc.get("max_spread_points", 30)))
        self.max_trades_per_day = max(0, int(sc.get("max_trades_per_day", 0)))
        self.cooldown_seconds = max(0.0, float(sc.get("cooldown_seconds", 0)))
        self.cooldown_after_loss_seconds = max(
            self.cooldown_seconds, float(sc.get("cooldown_after_loss_seconds", 0))
        )
        # --- дневные предохранители (реальный счёт) ---------------------------
        self.daily_loss_limit_usd = max(
            0.0, float(sc.get("daily_loss_limit_usd", 0.0))
        )
        self.daily_profit_target_usd = max(
            0.0, float(sc.get("daily_profit_target_usd", 0.0))
        )
        self.max_consecutive_losses = max(
            0, int(sc.get("max_consecutive_losses", 0))
        )
        self.loss_streak_pause_minutes = max(
            0.0, float(sc.get("loss_streak_pause_minutes", 0.0))
        )
        self.skip_hours = {int(hour) for hour in (sc.get("skip_hours") or [23, 0])}
        self.skip_weekend = bool(sc.get("skip_weekend", True))
        self.max_margin_use = float(sc.get("max_margin_use", 0.80))
        self.deviation = int(sc.get("deviation_points", 20))
        self.allow_live = bool(sc.get("allow_live", False))
        self.notify_trades = bool(sc.get("notify_trades", False))
        self.notify_startup = bool(sc.get("notify_startup", True))
        self.status_seconds = max(5.0, float(sc.get("status_seconds", 60)))
        self.skip_log_seconds = max(5.0, float(sc.get("skip_log_seconds", 30)))

        self.state_path = ROOT / str(sc.get("state_path", "data/micro_state.json"))
        self.journal_path = ROOT / str(sc.get("journal_path", "data/micro.csv"))
        self.log_path = ROOT / str(sc.get("log_path", "data/micro.log"))
        self.shadow_enabled = bool(sc.get("shadow_log", True))
        self.shadow_path = ROOT / str(
            sc.get("shadow_path") or f"data/shadow_{self.variant}.csv"
        )
        for path in (
            self.state_path,
            self.journal_path,
            self.log_path,
            self.shadow_path,
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._prepare_journal()
        self._prepare_shadow()
        if self.entry_mode == "random" and self.random_rate_per_hour <= 0:
            self.random_rate_per_hour = self._auto_rate_from_shadow()
        self._shadow_last: dict[str, float] = {}
        self._pending_meta: dict[str, dict] = {}
        self._paper_meta: dict[str, dict] = {}

        self.info = ensure_symbol(self.symbol)
        self.point = float(self.info.point) or 0.01
        self.digits = int(self.info.digits or 2)
        self.stops_level = int(getattr(self.info, "trade_stops_level", 0) or 0)
        self.contract = float(getattr(self.info, "trade_contract_size", 100.0) or 100.0)
        self.server_offset = 2
        try:
            offset = server_utc_offset_hours(self.symbol)
            if -12 <= offset <= 14:
                self.server_offset = offset
        except Exception:  # noqa: BLE001
            pass

        self.account = get_account_info()
        self._check_account()

        self.state = self._load_state()
        # Первый запуск после обновления: стартовый баланс дня ещё не записан.
        if float(self.state.get("day_start_balance", 0.0) or 0.0) <= 0:
            balance = float(getattr(self.account, "balance", 0.0) or 0.0)
            if balance > 0:
                self.state["day_start_balance"] = balance
                if not self.state.get("day"):
                    self.state["day"] = datetime.now(timezone.utc).strftime(
                        "%Y-%m-%d"
                    )
                self._save_state()
        self._ticks: deque[tuple[float, float]] = deque()
        self._regime_cache: dict | None = None
        self._news_events: list[tuple[float, str]] = []
        self._news_next_try = 0.0
        self._news_ok = False
        self._news_warned = 0.0
        self._known_positions: set[int] = set()
        self.paper: dict[str, dict] = {}
        self.paper_pending: dict[str, dict] | None = None
        self._paper_placed_at = 0.0
        self._paper_seq = 0
        self._last_status = 0.0
        self._last_skip_log = 0.0
        self._bot = self._make_bot()

    # --- служебное ---------------------------------------------------------
    def log(self, message: str) -> None:
        line = f"[{_now_utc()}] {message}"
        print(line, flush=True)
        try:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    def journal(self, event: str, **fields) -> None:
        row = {column: "" for column in MICRO_JOURNAL_COLUMNS}
        row["ts_utc"] = _now_utc()
        row["event"] = event
        row["experiment_id"] = self.experiment_id
        row["git_commit"] = self.git_commit
        row["variant"] = self.variant
        extra: list[str] = []
        for key, value in fields.items():
            if key in row:
                row[key] = value
            else:
                extra.append(f"{key}={value}")
        if extra:
            row["note"] = " ".join(part for part in (str(row["note"]), *extra) if part)
        new_file = not self.journal_path.exists() or self.journal_path.stat().st_size == 0
        try:
            with self.journal_path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=MICRO_JOURNAL_COLUMNS)
                if new_file:
                    writer.writeheader()
                writer.writerow(row)
        except OSError as exc:
            self.log(f"журнал не записан: {exc}")

    def _prepare_journal(self) -> None:
        """Не переписывать старый журнал: при смене схемы убрать его в архив."""
        if not self.journal_path.exists() or self.journal_path.stat().st_size == 0:
            return
        try:
            with self.journal_path.open("r", encoding="utf-8", newline="") as fh:
                header = next(csv.reader(fh), [])
        except OSError:
            return
        if header == MICRO_JOURNAL_COLUMNS:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive = self.journal_path.with_name(
            f"{self.journal_path.stem}.legacy-{stamp}{self.journal_path.suffix}"
        )
        try:
            self.journal_path.replace(archive)
            self.log(f"старый журнал без новых полей перемещён в {archive.name}")
        except OSError as exc:
            self.log(f"не удалось архивировать старый журнал: {exc}")

    def _prepare_shadow(self) -> None:
        """Старый shadow-лог без experiment_id не дописывать: убрать в архив."""
        if not self.shadow_enabled:
            return
        if not self.shadow_path.exists() or self.shadow_path.stat().st_size == 0:
            return
        try:
            with self.shadow_path.open("r", encoding="utf-8", newline="") as fh:
                header = next(csv.reader(fh), [])
        except OSError:
            return
        if header == SHADOW_COLUMNS:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        archive = self.shadow_path.with_name(
            f"{self.shadow_path.stem}.legacy-{stamp}{self.shadow_path.suffix}"
        )
        try:
            self.shadow_path.replace(archive)
            self.log(f"старый shadow-лог без experiment_id перемещён в {archive.name}")
        except OSError as exc:
            self.log(f"не удалось архивировать старый shadow-лог: {exc}")

    def _auto_rate_from_shadow(self) -> float:
        """Частота сигналов образца по накопленному shadow-логу."""
        path = ROOT / f"data/shadow_{self.random_like}.csv"
        try:
            with path.open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
        except OSError:
            return 8.0
        stamps = []
        for row in rows:
            try:
                stamps.append(int(row.get("ts_msc") or 0))
            except (TypeError, ValueError):
                continue
        stamps = sorted(value for value in stamps if value > 0)
        if len(stamps) < 10:
            return 8.0
        span_hours = max(1.0, (stamps[-1] - stamps[0]) / 3_600_000.0)
        rate = len(stamps) / span_hours
        return max(0.5, min(60.0, rate))

    def _make_bot(self):
        if self.no_telegram or not (self.notify_trades or self.notify_startup):
            return None
        try:
            from .telegram import TelegramBot

            bot = TelegramBot.from_config(self.cfg)
            if bot.enabled and bot.admin_chat_id:
                return bot
        except Exception as exc:  # noqa: BLE001 - уведомления не должны ронять торговлю
            self.log(f"Telegram: {exc}")
        return None

    def notify(self, text: str) -> None:
        if self._bot is None:
            return
        try:
            self._bot.send(self._bot.admin_chat_id, text)
        except Exception as exc:  # noqa: BLE001
            self.log(f"Telegram: {exc}")

    def notify_trade(self, text: str) -> None:
        if self.notify_trades:
            self.notify(text)

    def _check_account(self) -> None:
        account = self.account
        if account is None:
            raise RuntimeError("Нет данных счёта MT5 — проверьте подключение терминала")
        mode = int(getattr(account, "trade_mode", 2))
        real = int(getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2))
        if mode == real and not self.allow_live:
            raise RuntimeError(
                "Счёт реальный, а micro.allow_live = false. "
                "Микро-скальпер работает только на демо. Если это осознанное "
                "решение — поставьте allow_live: true в config.json."
            )
        if not bool(getattr(account, "trade_allowed", True)):
            raise RuntimeError("Торговля на счёте запрещена (trade_allowed = false)")
        if not bool(getattr(account, "trade_expert", True)):
            self.log("ВНИМАНИЕ: в терминале выключена алгоритмическая торговля")

    # --- состояние ---------------------------------------------------------
    def _load_state(self) -> dict:
        default = {
            "day": "",
            "trades_today": 0,
            "last_entry_ts": 0.0,
            "cooldown_until": 0.0,
            "day_pnl": 0.0,
            "day_start_balance": 0.0,
            "loss_streak": 0,
            "day_blocked": False,
            "day_block_reason": "",
            "positions": {},
            "pending": {"buy": 0, "sell": 0, "placed_at": 0.0},
        }
        if not self.state_path.exists():
            return default
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
        if not isinstance(data, dict):
            return default
        for key, value in default.items():
            data.setdefault(key, value)
        if not isinstance(data.get("positions"), dict):
            data["positions"] = {}
        if not isinstance(data.get("pending"), dict):
            data["pending"] = {"buy": 0, "sell": 0, "placed_at": 0.0}
        return data

    def _save_state(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        try:
            tmp.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(self.state_path)
        except OSError as exc:
            self.log(f"состояние не сохранено: {exc}")

    def _roll_day(self, tick) -> None:
        day = datetime.fromtimestamp(int(tick.time), tz=timezone.utc).strftime("%Y-%m-%d")
        if self.state.get("day") != day:
            self.state["day"] = day
            self.state["trades_today"] = 0
            self.state["day_pnl"] = 0.0
            self.state["loss_streak"] = 0
            self.state["day_blocked"] = False
            self.state["day_block_reason"] = ""
            account = get_account_info() or self.account
            self.state["day_start_balance"] = float(
                getattr(account, "balance", 0.0) or 0.0
            )
            self._save_state()
            self.log(
                f"новый день {day}: лимиты сброшены, стартовый баланс "
                f"{self.state['day_start_balance']:.2f}"
            )

    # --- брокер ------------------------------------------------------------
    def positions(self) -> dict[int, object]:
        result = {}
        for pos in mt5.positions_get(symbol=self.symbol) or ():
            if int(getattr(pos, "magic", 0)) == self.magic:
                result[int(pos.ticket)] = pos
        return result

    def pending_orders(self) -> dict[int, object]:
        result = {}
        for order in mt5.orders_get(symbol=self.symbol) or ():
            if int(getattr(order, "magic", 0)) == self.magic:
                result[int(order.ticket)] = order
        return result

    @staticmethod
    def _pos_side(pos) -> str:
        return "buy" if int(pos.type) == mt5.POSITION_TYPE_BUY else "sell"

    @staticmethod
    def _order_side(order) -> str:
        if int(order.type) in (mt5.ORDER_TYPE_BUY_STOP, mt5.ORDER_TYPE_BUY_LIMIT):
            return "buy"
        if int(order.type) in (mt5.ORDER_TYPE_SELL_STOP, mt5.ORDER_TYPE_SELL_LIMIT):
            return "sell"
        return ""

    def _filling_mode(self) -> int:
        mask = int(getattr(self.info, "filling_mode", 0))
        if mask & 2:
            return mt5.ORDER_FILLING_IOC
        if mask & 1:
            return mt5.ORDER_FILLING_FOK
        return mt5.ORDER_FILLING_RETURN

    def _round_lot(self, lot: float) -> float:
        step = float(self.info.volume_step or 0.01)
        min_lot = float(self.info.volume_min or step)
        max_lot = float(self.info.volume_max or lot)
        value = round(round(lot / step) * step, 8)
        return max(min_lot, min(value, max_lot))

    def _lot(self) -> float:
        lot = self.lot
        account = self.account or get_account_info()
        if self.lot_per_100_usd > 0 and account is not None:
            lot = float(account.balance) / 100.0 * self.lot_per_100_usd
        return self._round_lot(min(lot, self.max_lot))

    def _spread_points(self, tick) -> float:
        if tick is None or self.point <= 0:
            return 0.0
        return max(0.0, (float(tick.ask) - float(tick.bid)) / self.point)

    def _sim_tick(self, tick):
        """Подменяет bid/ask на искусственный спред. Только для paper/dry-run."""
        if (
            tick is None
            or not self.dry_run
            or self.sim_spread_points <= 0
            or self.point <= 0
        ):
            return tick
        mid = (float(tick.bid) + float(tick.ask)) / 2.0
        half = self.sim_spread_points * self.point / 2.0
        return SimpleNamespace(
            bid=mid - half,
            ask=mid + half,
            time=float(tick.time),
            volume=getattr(tick, "volume", 0),
            volume_real=getattr(tick, "volume_real", 0.0),
        )

    def _sim_exit_price(self, side: str, price: float) -> float:
        """Худшая цена выхода из-за задержки/проскальзывания."""
        slip = self.sim_exit_slip_points * self.point
        if slip <= 0:
            return float(price)
        return float(price) - slip if side == "buy" else float(price) + slip

    def _min_stop_price(self) -> float:
        return max(self.stops_level * self.point, 2 * self.point)

    def _tick_fresh(self, tick) -> bool:
        if tick is None or tick.time <= 0 or tick.bid <= 0 or tick.ask <= 0:
            return False
        now_server = time.time() + self.server_offset * 3600
        return now_server - float(tick.time) <= 300

    def _session_ok(self, tick) -> bool:
        moment = datetime.fromtimestamp(int(tick.time), tz=timezone.utc)
        if self.skip_weekend and moment.weekday() >= 5:
            return False
        if moment.hour in self.skip_hours:
            return False
        return True

    def _send(self, request: dict):
        """Отправляет заявку с повторами. None не повторяем, чтобы не удвоить вход."""
        last = None
        for attempt in range(3):
            result = mt5.order_send(request)
            last = result
            if result is None:
                self.log(f"order_send вернул None: {mt5.last_error()}")
                return None
            if result.retcode == mt5.TRADE_RETCODE_DONE:
                return result
            if result.retcode == getattr(mt5, "TRADE_RETCODE_INVALID_FILL", 10030):
                request = dict(request)
                request["type_filling"] = mt5.ORDER_FILLING_RETURN
                self.log("filling не принят — пробую RETURN")
                continue
            if result.retcode in RETRY_CODES and attempt < 2:
                time.sleep(0.2)
                continue
            break
        return last

    def _margin_ok(self, side: str, price: float, lot: float) -> bool:
        order_type = mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL
        try:
            margin = mt5.order_calc_margin(order_type, self.symbol, lot, price)
        except Exception:  # noqa: BLE001
            margin = None
        account = get_account_info()
        if account is None:
            return True
        free = float(getattr(account, "margin_free", 0.0) or 0.0)
        if free <= 0:
            return False
        if margin is None:
            return True
        return float(margin) <= free * self.max_margin_use

    # --- импульс (для умного выхода) ---------------------------------------
    def _append_tick(self, tick) -> None:
        mid = (float(tick.bid) + float(tick.ask)) / 2.0
        now = time.time()
        # После паузы/сна ПК старые тики дают ложный «импульс» — сбрасываем.
        if self._ticks and now - self._ticks[-1][0] > max(5.0, self.momentum_seconds * 2):
            self._ticks.clear()
        self._ticks.append((now, mid))
        cutoff = now - max(60.0, self.momentum_seconds * 4.0)
        while self._ticks and self._ticks[0][0] < cutoff:
            self._ticks.popleft()

    def _momentum_points(self) -> float:
        """Изменение середины за `momentum_seconds`, в пунктах."""
        if len(self._ticks) < 2:
            return 0.0
        now, current = self._ticks[-1]
        target = now - self.momentum_seconds
        if self._ticks[0][0] > target + 0.75:
            return 0.0  # ещё не накопили окно
        sample = self._ticks[0]
        for ts, mid in self._ticks:
            if ts >= target:
                sample = (ts, mid)
                break
        return (current - sample[1]) / self.point

    def _move_points(self, seconds: float) -> float:
        """Изменение середины за `seconds` секунд, в пунктах.

        0.0 означает «окно ещё не накоплено» — такой фильтр не блокирует вход.
        """
        if len(self._ticks) < 2:
            return 0.0
        now, current = self._ticks[-1]
        target = now - max(1.0, seconds)
        if self._ticks[0][0] > target + 0.75:
            return 0.0
        sample = self._ticks[0]
        for ts, mid in self._ticks:
            if ts >= target:
                sample = (ts, mid)
                break
        return (current - sample[1]) / self.point

    def _regime(self) -> dict:
        """Диапазон и EMA-тренд по старшим барам (кэш на несколько секунд)."""
        now = time.time()
        if (
            self._regime_cache is not None
            and now - float(self._regime_cache.get("ts", 0.0))
            < self.regime_refresh_seconds
        ):
            return self._regime_cache

        info = {
            "ts": now,
            "range": 0.0,
            "trend": "flat",
            "close": 0.0,
            "ema": 0.0,
            "ok": False,
            "why": "",
        }
        count = max(
            self.regime_minutes + 2,
            self.trend_ema_period + self.trend_slope_bars + 5,
            2 * self.breakout_bars + 2,
        )
        try:
            df = get_rates(self.symbol, self.regime_timeframe, count)
        except Exception as exc:  # noqa: BLE001 - нет данных не должны ронять цикл
            info["why"] = f"нет {self.regime_timeframe}: {exc}"
            self._regime_cache = info
            return info
        if df is None or len(df) < 5:
            info["why"] = f"мало {self.regime_timeframe} баров"
            self._regime_cache = info
            return info

        # Текущий незакрытый бар не учитываем: он ещё меняется.
        closed = df.iloc[:-1] if len(df) > 1 else df
        window = closed.tail(self.regime_minutes)
        info["range"] = (
            float(window["high"].max()) - float(window["low"].min())
        ) / self.point

        # Последняя закрытая свеча: нужна для фильтра «широкая свеча».
        last_bar = closed.iloc[-1]
        info["bar_range"] = (
            float(last_bar["high"]) - float(last_bar["low"])
        ) / self.point

        # V4: диапазон последних N баров и предыдущего окна для сжатия.
        brk = closed.tail(self.breakout_bars)
        info["breakout_high"] = float(brk["high"].max())
        info["breakout_low"] = float(brk["low"].min())
        info["breakout_range"] = (
            info["breakout_high"] - info["breakout_low"]
        ) / self.point
        if len(closed) >= 2 * self.breakout_bars:
            prev = closed.iloc[-2 * self.breakout_bars : -self.breakout_bars]
            info["prev_breakout_range"] = (
                float(prev["high"].max()) - float(prev["low"].min())
            ) / self.point
        else:
            info["prev_breakout_range"] = 0.0

        closes = closed["close"].astype(float)
        ema = closes.ewm(span=self.trend_ema_period, adjust=False).mean()
        info["close"] = float(closes.iloc[-1])
        info["ema"] = float(ema.iloc[-1])
        back = min(self.trend_slope_bars, len(ema) - 1)
        slope = info["ema"] - float(ema.iloc[-1 - back])
        if info["close"] > info["ema"] and slope > 0:
            info["trend"] = "up"
        elif info["close"] < info["ema"] and slope < 0:
            info["trend"] = "down"
        info["ok"] = True
        self._regime_cache = info
        return info

    def _load_news(self) -> None:
        """Подтягивает календарь ForexFactory (кэш 30 мин) для фильтра V3."""
        if not self.news_filter:
            return
        now = time.time()
        if now < self._news_next_try:
            return
        self._news_next_try = now + self.news_refresh_seconds
        try:
            from .news import NewsDigest

            cfg = dict(self.cfg)
            news_cfg = dict(cfg.get("news") or {})
            news_cfg["impacts"] = list(self.news_impact)
            news_cfg["currencies"] = list(self.news_currencies)
            news_cfg["tz"] = "UTC"
            cfg["news"] = news_cfg
            digest = NewsDigest(cfg, self.cfg_path)
            day = datetime.now(timezone.utc).astimezone(digest.tz).date()
            events = digest.fetch_events(day)
        except Exception as exc:  # noqa: BLE001 - сеть не должна ронять торговлю
            self._news_next_try = now + 60.0
            if now - self._news_warned >= 300:
                self._news_warned = now
                self.log(f"новости недоступны: {exc}")
            return

        self._news_events = [
            (
                event.when.astimezone(timezone.utc).timestamp(),
                f"{event.country} {event.title} [{event.impact}]",
            )
            for event in events
            if event.impact in self.news_impact
            and (not self.news_currencies or event.country in self.news_currencies)
        ]
        self._news_ok = True
        if self._news_events:
            nearest = min(self._news_events, key=lambda item: abs(item[0] - now))
            moment = datetime.fromtimestamp(nearest[0], tz=timezone.utc)
            self.log(
                f"новости: {len(self._news_events)} событий, ближайшее "
                f"{moment.strftime('%H:%M')} UTC — {nearest[1]}"
            )

    def _news_blocked(self, now_ts: float) -> str:
        if not self.news_filter:
            return ""
        self._load_news()
        if not self._news_ok:
            return "новости не загружены — вход запрещён"
        for ts, title in self._news_events:
            before = ts - self.news_before_minutes * 60
            after = ts + self.news_after_minutes * 60
            if before <= now_ts <= after:
                delta = (ts - now_ts) / 60.0
                when = (
                    f"через {delta:.0f} мин"
                    if delta >= 0
                    else f"{abs(delta):.0f} мин назад"
                )
                return f"новость {when}: {title}"
        return ""

    def _news_flatten_window(self, now_ts: float) -> str:
        """Название новости, если позицию пора закрыть перед событием."""
        if not self.news_filter or self.news_flatten_minutes <= 0:
            return ""
        self._load_news()
        for ts, title in self._news_events:
            start = ts - self.news_flatten_minutes * 60
            end = ts + self.news_after_minutes * 60
            if start <= now_ts <= end:
                return title
        return ""

    def _gate(self, tick) -> tuple[str | None, str, dict]:
        """Решает, в какую сторону входить. 'both' — старое поведение."""
        details = {
            "spread": self._spread_points(tick),
            "mom": self._momentum_points(),
        }
        if details["spread"] > self.max_spread_points:
            if self.cancel_stale_orders:
                details["cancel"] = True
            return (
                None,
                f"спред {details['spread']:.0f} > {self.max_spread_points:.0f}",
                details,
            )
        if self.news_filter:
            news_why = self._news_blocked(time.time())
            if news_why:
                details["news"] = news_why
                return None, news_why, details
        if self.entry_mode == "bracket":
            return "both", "", details
        if self.entry_mode == "random":
            # Сторона и момент выбираются пуассоновским планировщиком в tick().
            return None, "random: ждём плановый вход", details

        regime = self._regime()
        details["range"] = float(regime.get("range", 0.0))
        details["trend"] = str(regime.get("trend", "flat"))
        details["bar_range"] = float(regime.get("bar_range", 0.0))
        if not regime.get("ok"):
            return None, str(regime.get("why") or "нет режима"), details

        # Не входим сразу после широкой свечи или вертикального рывка.
        if (
            self.max_bar_range_points > 0
            and details["bar_range"] > self.max_bar_range_points
        ):
            if self.cancel_stale_orders:
                details["cancel"] = True
            return (
                None,
                f"широкая свеча {details['bar_range']:.0f} > "
                f"{self.max_bar_range_points:.0f} пт",
                details,
            )
        if self.fast_move_max_points > 0:
            move = self._move_points(self.fast_move_seconds)
            details["move"] = move
            if abs(move) > self.fast_move_max_points:
                if self.cancel_stale_orders:
                    details["cancel"] = True
                return (
                    None,
                    f"рывок {move:+.0f} пт за {self.fast_move_seconds:.0f} с > "
                    f"{self.fast_move_max_points:.0f}",
                    details,
                )

        if self.entry_mode == "breakout":
            return self._gate_breakout(tick, details, regime)

        rng = details["range"]
        if rng < self.regime_min_range_points:
            return (
                None,
                f"рынок стоит: {rng:.0f} < {self.regime_min_range_points:.0f} пт",
                details,
            )
        if self.regime_max_range_points > 0 and rng > self.regime_max_range_points:
            if self.cancel_stale_orders:
                details["cancel"] = True
            return None, f"слишком широкий диапазон {rng:.0f} пт", details

        mom = details["mom"]
        if self.entry_mode == "limit":
            # V2: входим лимитом на откате в сторону EMA-тренда.
            if details["trend"] == "up":
                side = "buy"
            elif details["trend"] == "down":
                side = "sell"
            else:
                return None, "нет тренда для лимитного входа", details
            # Импульс проверяем только в момент выставления заявки: если он
            # направлен против тренда, это не откат, а разворот.
            if self.limit_momentum_min_points > 0:
                if side == "buy" and mom < self.limit_momentum_min_points:
                    return (
                        None,
                        f"импульс {mom:+.0f} < "
                        f"{self.limit_momentum_min_points:.0f} для лимита",
                        details,
                    )
                if side == "sell" and mom > -self.limit_momentum_min_points:
                    return (
                        None,
                        f"импульс {mom:+.0f} > "
                        f"-{self.limit_momentum_min_points:.0f} для лимита",
                        details,
                    )
            if (
                self.limit_momentum_max_points > 0
                and abs(mom) > self.limit_momentum_max_points
            ):
                return None, f"импульс перегрет {mom:+.0f} для лимита", details
            return side, "", details

        if abs(mom) < self.momentum_min_points:
            return (
                None,
                f"импульс {mom:+.0f} < {self.momentum_min_points:.0f}",
                details,
            )
        if self.momentum_max_points > 0 and abs(mom) > self.momentum_max_points:
            return None, f"импульс перегрет {mom:+.0f}", details

        side = "buy" if mom > 0 else "sell"
        want_trend = "up" if side == "buy" else "down"
        if self.trend_filter and details["trend"] != want_trend:
            return None, f"против тренда ({details['trend']})", details
        return side, "", details

    def _gate_breakout(
        self, tick, details: dict, regime: dict
    ) -> tuple[str | None, str, dict]:
        """V4: пробой сжатия последних M1-баров."""
        rng = float(regime.get("breakout_range", 0.0))
        high = float(regime.get("breakout_high", 0.0))
        low = float(regime.get("breakout_low", 0.0))
        details["breakout_range"] = rng
        details["breakout_high"] = high
        details["breakout_low"] = low
        if rng <= 0:
            return None, "нет диапазона для пробоя", details
        if rng < self.breakout_min_range_points:
            if self.cancel_stale_orders:
                details["cancel"] = True
            return (
                None,
                f"узкий диапазон {rng:.0f} < "
                f"{self.breakout_min_range_points:.0f} пт",
                details,
            )
        if (
            self.breakout_max_range_points > 0
            and rng > self.breakout_max_range_points
        ):
            if self.cancel_stale_orders:
                details["cancel"] = True
            return (
                None,
                f"широкий диапазон {rng:.0f} > "
                f"{self.breakout_max_range_points:.0f} пт",
                details,
            )
        if self.breakout_squeeze_ratio > 0:
            prev = float(regime.get("prev_breakout_range", 0.0))
            details["prev_breakout_range"] = prev
            if prev > 0 and rng > prev * self.breakout_squeeze_ratio:
                if self.cancel_stale_orders:
                    details["cancel"] = True
                return (
                    None,
                    f"нет сжатия: {rng:.0f} > "
                    f"{prev:.0f}*{self.breakout_squeeze_ratio:.2f}",
                    details,
                )

        trend = details["trend"]
        if trend == "up":
            side = "buy"
        elif trend == "down":
            side = "sell"
        else:
            if self.cancel_stale_orders:
                details["cancel"] = True
            return None, "нет тренда для пробоя", details

        mom = details["mom"]
        if self.breakout_momentum_min_points > 0:
            if side == "buy" and mom < self.breakout_momentum_min_points:
                return (
                    None,
                    f"импульс {mom:+.0f} < "
                    f"{self.breakout_momentum_min_points:.0f} для пробоя",
                    details,
                )
            if side == "sell" and mom > -self.breakout_momentum_min_points:
                return (
                    None,
                    f"импульс {mom:+.0f} > "
                    f"-{self.breakout_momentum_min_points:.0f} для пробоя",
                    details,
                )
        if (
            self.breakout_momentum_max_points > 0
            and abs(mom) > self.breakout_momentum_max_points
        ):
            return None, f"импульс перегрет {mom:+.0f} для пробоя", details

        buffer = self.breakout_buffer_points * self.point
        ask = float(tick.ask)
        bid = float(tick.bid)
        if side == "buy":
            level = high + buffer
            if ask >= level:
                if self.cancel_stale_orders:
                    details["cancel"] = True
                return None, "пробой уже произошёл", details
            dist = (level - ask) / self.point
        else:
            level = low - buffer
            if bid <= level:
                if self.cancel_stale_orders:
                    details["cancel"] = True
                return None, "пробой уже произошёл", details
            dist = (bid - level) / self.point
        details["breakout_level"] = level
        if dist > self.breakout_max_distance_points:
            if self.cancel_stale_orders:
                details["cancel"] = True
            return (
                None,
                f"далеко до пробоя {dist:.0f} > "
                f"{self.breakout_max_distance_points:.0f} пт",
                details,
            )
        return side, "", details

    # --- заявки ------------------------------------------------------------
    def _expected_pending_count(self) -> int:
        if self.entry_mode in ("adaptive", "limit", "breakout"):
            return 1 if (self.allow_buy or self.allow_sell) else 0
        return int(self.allow_buy) + int(self.allow_sell)

    def _is_limit_entry(self) -> bool:
        return self.entry_mode == "limit" or (
            self.entry_mode == "random" and self.random_style == "limit"
        )

    def _bracket_prices(
        self, tick, gate: tuple[str | None, str, dict] | None = None
    ) -> tuple[dict | None, str, dict]:
        side, why, details = gate if gate is not None else self._gate(tick)
        if side is None:
            return None, why, details

        # Отложки симметричны относительно середины: Buy Stop = mid + trigger,
        # Sell Stop = mid − trigger. Для limit — наоборот: Buy Limit ниже
        # середины, Sell Limit выше (ждём откат).
        half_spread = (float(tick.ask) - float(tick.bid)) / 2.0
        trigger = max(
            self.trigger_points * self.point,
            self.stops_level * self.point + 2 * self.point + half_spread,
        )
        sl_offset = self.sl_offset_points * self.point
        mid = (float(tick.bid) + float(tick.ask)) / 2.0
        min_stop = self._min_stop_price()
        prices: dict[str, dict] = {}
        if self._is_limit_entry():
            offset = self.limit_offset_points * self.point
            sl_dist = self.limit_sl_points * self.point
            if side in ("both", "buy") and self.allow_buy:
                price = round(mid - offset, self.digits)
                sl = round(min(price - sl_dist, price - min_stop), self.digits)
                prices["buy"] = {"price": price, "sl": sl}
            if side in ("both", "sell") and self.allow_sell:
                price = round(mid + offset, self.digits)
                sl = round(max(price + sl_dist, price + min_stop), self.digits)
                prices["sell"] = {"price": price, "sl": sl}
        elif self.entry_mode == "breakout":
            regime = self._regime()
            high = float(regime.get("breakout_high", 0.0))
            low = float(regime.get("breakout_low", 0.0))
            buffer = self.breakout_buffer_points * self.point
            sl_dist = self.breakout_sl_points * self.point
            if side in ("both", "buy") and self.allow_buy and high > 0:
                price = round(high + buffer, self.digits)
                if price <= float(tick.ask) + min_stop:
                    return None, "уровень пробоя уже пройден", details
                sl = round(min(price - sl_dist, price - min_stop), self.digits)
                prices["buy"] = {"price": price, "sl": sl}
            if side in ("both", "sell") and self.allow_sell and low > 0:
                price = round(low - buffer, self.digits)
                if price >= float(tick.bid) - min_stop:
                    return None, "уровень пробоя уже пройден", details
                sl = round(max(price + sl_dist, price + min_stop), self.digits)
                prices["sell"] = {"price": price, "sl": sl}
        else:
            if side in ("both", "buy") and self.allow_buy:
                price = round(mid + trigger, self.digits)
                sl = round(min(mid - sl_offset, price - min_stop), self.digits)
                prices["buy"] = {"price": price, "sl": sl}
            if side in ("both", "sell") and self.allow_sell:
                price = round(mid - trigger, self.digits)
                sl = round(max(mid + sl_offset, price + min_stop), self.digits)
                prices["sell"] = {"price": price, "sl": sl}
        if not prices:
            return None, f"сторона {side} выключена в конфиге", details
        details["buy_price"] = prices.get("buy", {}).get("price", 0.0)
        details["sell_price"] = prices.get("sell", {}).get("price", 0.0)
        details["buy_sl"] = prices.get("buy", {}).get("sl", 0.0)
        details["sell_sl"] = prices.get("sell", {}).get("sl", 0.0)
        return prices, "", details

    def _place_bracket(
        self, tick, gate: tuple[str | None, str, dict] | None = None
    ) -> bool:
        prices, why, details = self._bracket_prices(tick, gate)
        if not prices:
            self._log_skip(why, details)
            return False
        lot = self._lot()
        first = next(iter(prices.values()))
        if not self._margin_ok("buy", float(first["price"]), lot):
            self._log_skip("не хватает свободной маржи", details)
            return False

        placed: dict[str, int] = {}
        is_limit = self._is_limit_entry()
        label = "LIMIT" if is_limit else "STOP"
        signal_ms = int(time.time() * 1000)
        spread_signal = round(
            float(details.get("spread", self._spread_points(tick))), 1
        )
        meta: dict[str, dict] = {}
        for side, level in prices.items():
            if is_limit:
                order_type = (
                    mt5.ORDER_TYPE_BUY_LIMIT
                    if side == "buy"
                    else mt5.ORDER_TYPE_SELL_LIMIT
                )
            else:
                order_type = (
                    mt5.ORDER_TYPE_BUY_STOP
                    if side == "buy"
                    else mt5.ORDER_TYPE_SELL_STOP
                )
            request = {
                "action": mt5.TRADE_ACTION_PENDING,
                "symbol": self.symbol,
                "volume": lot,
                "type": order_type,
                "price": level["price"],
                "sl": level["sl"],
                "tp": 0.0,
                "deviation": self.deviation,
                "magic": self.magic,
                "comment": f"micro {side} {label.lower()}"[:27],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling_mode(),
            }
            sent_ms = int(time.time() * 1000)
            result = self._send(request)
            if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                placed[side] = int(getattr(result, "order", 0) or 0)
                meta[side] = {
                    "signal_ts_msc": signal_ms,
                    "order_sent_ts_msc": sent_ms,
                    "requested_price": float(level["price"]),
                    "spread_at_signal": spread_signal,
                }
            else:
                code = getattr(result, "retcode", "?")
                comment = getattr(result, "comment", "")
                self.log(f"{side.upper()} {label} не поставлен: {code} {comment}")
                self.journal(
                    "bracket_error",
                    side=side,
                    price=level["price"],
                    sl=level["sl"],
                    lot=lot,
                    note=f"{code} {comment}",
                )

        if len(placed) != len(prices):
            for ticket in placed.values():
                if ticket:
                    self._cancel_ticket(ticket, "partial")
            return False

        self._pending_meta = meta
        self.state["pending"] = {
            "buy": placed.get("buy", 0),
            "sell": placed.get("sell", 0),
            "placed_at": time.time(),
            "meta": meta,
        }
        self._save_state()
        parts = [
            f"{name.upper()} {label} {level['price']:.2f} (SL {level['sl']:.2f})"
            for name, level in prices.items()
        ]
        extra = f" | spread {details.get('spread', 0):.0f} | mom {details.get('mom', 0):+.0f}"
        if "range" in details:
            extra += f" | range {details['range']:.0f} | trend {details.get('trend', '?')}"
        self.log(f"{label} {lot:g}: " + " | ".join(parts) + extra)
        first_side = next(iter(prices))
        event = (
            "limit"
            if is_limit
            else ("breakout" if self.entry_mode == "breakout" else "bracket")
        )
        self.journal(
            event,
            side=first_side if len(prices) == 1 else "both",
            price=prices[first_side]["price"],
            sl=prices[first_side]["sl"],
            lot=lot,
            note=(
                " ".join(f"{name}={lvl['price']:.2f}/{lvl['sl']:.2f}" for name, lvl in prices.items())
                + f" spread={details.get('spread', 0):.0f}"
                + (f" range={details['range']:.0f} trend={details.get('trend', '?')}" if "range" in details else "")
            ),
        )
        return True

    def _cancel_ticket(self, ticket: int, reason: str) -> bool:
        request = {
            "action": mt5.TRADE_ACTION_REMOVE,
            "symbol": self.symbol,
            "order": int(ticket),
        }
        result = self._send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            self.log(f"снята заявка #{ticket} ({reason})")
            self.journal("cancel", ticket=int(ticket), reason=reason)
            return True
        code = getattr(result, "retcode", "?")
        comment = getattr(result, "comment", "")
        self.log(f"заявка #{ticket} не снята ({reason}): {code} {comment}")
        return False

    def _cancel_order(self, order, reason: str) -> bool:
        return self._cancel_ticket(int(order.ticket), reason)

    def _cancel_all_pending(self, reason: str) -> None:
        if self.dry_run:
            if self.paper_pending:
                self.paper_pending = None
                self._paper_meta = {}
                self.log(f"[DRY] заявки сняты ({reason})")
            return
        for order in list(self.pending_orders().values()):
            self._cancel_order(order, reason)
        self._pending_meta = {}
        self.state["pending"] = {"buy": 0, "sell": 0, "placed_at": 0.0}
        self._save_state()

    # --- дневные предохранители --------------------------------------------
    def _daily_pnl(self) -> float:
        """Текущий результат дня: по балансу на реале, по бумагам в dry-run."""
        if not self.dry_run:
            account = get_account_info() or self.account
            start = float(self.state.get("day_start_balance", 0.0) or 0.0)
            if account is not None and start > 0:
                return float(account.balance) - start
        return float(self.state.get("day_pnl", 0.0) or 0.0)

    def _check_daily_guard(self) -> None:
        if bool(self.state.get("day_blocked")):
            return
        if self.daily_loss_limit_usd <= 0 and self.daily_profit_target_usd <= 0:
            return
        pnl = self._daily_pnl()
        reason = ""
        if self.daily_loss_limit_usd > 0 and pnl <= -self.daily_loss_limit_usd:
            reason = f"дневной стоп {pnl:+.2f} $ <= -{self.daily_loss_limit_usd:.2f} $"
        elif self.daily_profit_target_usd > 0 and pnl >= self.daily_profit_target_usd:
            reason = f"дневная цель {pnl:+.2f} $ >= +{self.daily_profit_target_usd:.2f} $"
        if not reason:
            return
        self.state["day_blocked"] = True
        self.state["day_block_reason"] = reason
        self._save_state()
        self._cancel_all_pending("daily guard")
        self.log(f"ДНЕВНОЙ СТОП: {reason}. Новых входов сегодня не будет.")
        self.journal("daily_block", note=reason)
        self.notify(f"🛑 MICRO: {reason}\nНовых входов до следующего дня.")

    def reset_daily_guard(self) -> None:
        """Ручной сброс дневного стопа/цели (например, при перезапуске)."""
        account = get_account_info() or self.account
        self.state["day_blocked"] = False
        self.state["day_block_reason"] = ""
        self.state["loss_streak"] = 0
        self.state["day_pnl"] = 0.0
        self.state["cooldown_until"] = 0.0
        self.state["day_start_balance"] = float(
            getattr(account, "balance", 0.0) or 0.0
        )
        self._save_state()
        self.log("дневные ограничения сброшены вручную")

    # --- открытие/ведение реальных позиций ---------------------------------
    def _can_enter(self, now: float) -> tuple[bool, str]:
        if bool(self.state.get("day_blocked")):
            return False, str(
                self.state.get("day_block_reason") or "дневной лимит достигнут"
            )
        if (
            self.max_trades_per_day > 0
            and int(self.state.get("trades_today", 0)) >= self.max_trades_per_day
        ):
            return False, f"лимит {self.max_trades_per_day} сделок/день"
        cooldown_until = float(self.state.get("cooldown_until", 0.0) or 0.0)
        if now < cooldown_until:
            return False, f"пауза {cooldown_until - now:.0f} с"
        return True, ""

    def _better_sl(self, side: str, candidate: float, current: float, price: float) -> bool:
        min_stop = self._min_stop_price()
        if side == "buy":
            candidate = min(candidate, price - min_stop)
            if current <= 0:
                return candidate > 0
            return candidate > current + self.point / 2
        candidate = max(candidate, price + min_stop)
        if current <= 0:
            return candidate > 0
        return candidate < current - self.point / 2

    def _modify(self, pos, sl: float, reason: str) -> bool:
        sl = round(sl, self.digits)
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": self.symbol,
            "position": int(pos.ticket),
            "sl": sl,
            "tp": 0.0,
            "magic": self.magic,
        }
        result = self._send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            self.log(f"#{pos.ticket} {reason}: SL {sl:.2f} (TP нет)")
            self.journal(
                "modify",
                side=self._pos_side(pos),
                sl=sl,
                ticket=int(pos.ticket),
                reason=reason,
            )
            return True
        code = getattr(result, "retcode", "?")
        comment = getattr(result, "comment", "")
        self.log(f"#{pos.ticket} не изменена ({reason}): {code} {comment}")
        return False

    def _close_position(self, pos, tick, reason: str) -> None:
        side = self._pos_side(pos)
        price = float(tick.bid) if side == "buy" else float(tick.ask)
        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.symbol,
            "volume": float(pos.volume),
            "type": mt5.ORDER_TYPE_SELL if side == "buy" else mt5.ORDER_TYPE_BUY,
            "position": int(pos.ticket),
            "price": round(price, self.digits),
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": f"micro {reason.lower()}"[:27],
            "type_filling": self._filling_mode(),
        }
        result = self._send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            state = self.state["positions"].get(str(pos.ticket))
            if state is not None:
                state["close_reason"] = reason
                self._save_state()
            self.log(f"закрываю #{pos.ticket} {side.upper()} по {reason} @ {price:.2f}")
            self.journal(
                "close_request",
                side=side,
                price=price,
                ticket=int(pos.ticket),
                reason=reason,
            )
        else:
            code = getattr(result, "retcode", "?")
            comment = getattr(result, "comment", "")
            self.log(f"#{pos.ticket} не закрыта: {code} {comment}")

    def _enforce_single(self, positions: dict, tick) -> dict:
        """Если из-за гэпа сработали обе заявки — оставляем самую новую."""
        if len(positions) <= 1:
            return positions
        items = sorted(
            positions.items(),
            key=lambda item: int(getattr(item[1], "time", 0) or 0),
            reverse=True,
        )
        keep_ticket, keep_pos = items[0]
        for ticket, pos in items[1:]:
            self.log(f"OCO: лишняя позиция #{ticket} — закрываю")
            self._close_position(pos, tick, "OCO")
        return {keep_ticket: keep_pos}

    def _manage_real(self, positions: dict, tick) -> None:
        news_title = self._news_flatten_window(time.time())
        if news_title:
            self.log(f"закрываю позиции перед новостью: {news_title}")
            for pos in list(positions.values()):
                self._close_position(pos, tick, "NEWS")
            return
        for ticket, pos in list(positions.items()):
            state = self.state["positions"].get(str(ticket))
            if not state:
                continue
            side = str(state.get("side") or self._pos_side(pos))
            entry = float(state.get("entry") or pos.price_open)
            opened_at = int(state.get("opened_at") or getattr(pos, "time", 0) or tick.time)
            age = max(0.0, float(tick.time) - opened_at)
            price = float(tick.bid) if side == "buy" else float(tick.ask)
            profit_pts = (price - entry) / self.point
            if side == "sell":
                profit_pts = -profit_pts
            mfe = max(float(state.get("mfe", 0.0) or 0.0), profit_pts)
            mae = min(float(state.get("mae", 0.0) or 0.0), profit_pts)
            if mfe != state.get("mfe") or mae != state.get("mae"):
                state["mfe"] = mfe
                state["mae"] = mae
                self._save_state()
            current_sl = float(state.get("sl") or pos.sl or 0.0)

            # 1. Безубыток: прибыль достаточная — стоп в плюс.
            # 0 = выключено (нужно для эксперимента с фиксированными выходами).
            if self.be_trigger_points > 0 and profit_pts >= self.be_trigger_points:
                if side == "buy":
                    candidate = entry + self.be_buffer_points * self.point
                else:
                    candidate = entry - self.be_buffer_points * self.point
                if self._better_sl(side, candidate, current_sl, price):
                    if self._modify(pos, candidate, "BE"):
                        state["sl"] = round(candidate, self.digits)
                        current_sl = float(state["sl"])
                        self._save_state()

            # 2. Трейлинг: прибыль выросла — ведём стоп за ценой.
            if self.trail_start_points > 0 and profit_pts >= self.trail_start_points:
                if side == "buy":
                    candidate = price - self.trail_points * self.point
                else:
                    candidate = price + self.trail_points * self.point
                if self._better_sl(side, candidate, current_sl, price):
                    if self._modify(pos, candidate, "TRAIL"):
                        state["sl"] = round(candidate, self.digits)
                        current_sl = float(state["sl"])
                        self._save_state()

            # 3. Забрали достаточно — закрываем по рынку.
            if self.max_profit_points > 0 and profit_pts >= self.max_profit_points:
                self._close_position(pos, tick, "PROFIT")
                continue

            # 4. Импульс развернулся, а прибыль ещё есть — забираем.
            mom = self._momentum_points()
            if self.fade_points > 0 and profit_pts > 0 and (
                (side == "buy" and mom <= -self.fade_points)
                or (side == "sell" and mom >= self.fade_points)
            ):
                self._close_position(pos, tick, "FADE")
                continue

            # 5. Слишком долго висим без прогресса.
            if (
                self.stall_seconds > 0
                and age >= self.stall_seconds
                and profit_pts < self.stall_min_points
            ):
                self._close_position(pos, tick, "STALL")
                continue

            # 6. Максимальное удержание.
            if self.max_hold_seconds > 0 and age >= self.max_hold_seconds:
                self._close_position(pos, tick, "TIME")

    # --- бумажная торговля (dry-run) ---------------------------------------
    def _paper_tick(self, tick, gate=None) -> None:
        now = time.time()
        if self.paper:
            self._manage_paper(tick, now)
            if self.paper:
                return

        gate = gate if gate is not None else self._gate(tick)
        if self.paper_pending:
            age = now - self._paper_placed_at
            want = gate[0]
            stale = self.bracket_ttl_seconds > 0 and age > self.bracket_ttl_seconds
            flipped = bool(want) and want != "both" and want not in self.paper_pending
            news = bool(gate[2].get("news"))
            cancel = bool(gate[2].get("cancel"))
            if stale or flipped or news or cancel:
                reason = (
                    "news"
                    if news
                    else ("gate" if cancel else ("ttl" if stale else "bias flip"))
                )
                self._cancel_all_pending(reason)
            else:
                self._check_paper_trigger(tick, now)
                return

        ok, why = self._can_enter(now)
        if not ok:
            self._log_skip(why, {})
            return
        prices, why, details = self._bracket_prices(tick, gate)
        if not prices:
            self._log_skip(why, details)
            return
        self._place_paper_pending(prices, details, now)

    def _place_paper_pending(self, prices: dict, details: dict, now: float) -> None:
        self.paper_pending = prices
        self._paper_placed_at = now
        placed_ms = int(now * 1000)
        self._paper_meta = {
            side: {
                "signal_ts_msc": placed_ms,
                "order_sent_ts_msc": placed_ms,
                "requested_price": float(level["price"]),
                "spread_at_signal": round(float(details.get("spread", 0.0)), 1),
            }
            for side, level in prices.items()
        }
        label = "LIMIT" if self._is_limit_entry() else "STOP"
        parts = [
            f"{name.upper()} {label} {level['price']:.2f} (SL {level['sl']:.2f})"
            for name, level in prices.items()
        ]
        extra = f" | spread {details.get('spread', 0):.0f} | mom {details.get('mom', 0):+.0f}"
        if "range" in details:
            extra += f" | range {details['range']:.0f} | trend {details.get('trend', '?')}"
        self.log(f"[DRY] " + " | ".join(parts) + extra)
        first_side = next(iter(prices))
        if self.entry_mode == "random":
            event = "paper_limit" if self._is_limit_entry() else "paper_bracket"
        elif self.entry_mode == "limit":
            event = "paper_limit"
        elif self.entry_mode == "breakout":
            event = "paper_breakout"
        else:
            event = "paper_bracket"
        self.journal(
            event,
            side=first_side if len(prices) == 1 else "both",
            price=prices[first_side]["price"],
            sl=prices[first_side]["sl"],
            note=(
                " ".join(f"{name}={lvl['price']:.2f}/{lvl['sl']:.2f}" for name, lvl in prices.items())
                + f" spread={details.get('spread', 0):.0f}"
                + (f" range={details['range']:.0f} trend={details.get('trend', '?')}" if "range" in details else "")
            ),
        )

    def _schedule_random(self, now: float) -> None:
        rate = self.random_rate_per_hour / 3600.0
        if rate <= 0:
            self._next_random_ts = now + 60.0
        else:
            self._next_random_ts = now + self._random_rng.expovariate(rate)

    def _random_tick(self, tick) -> None:
        """V5: пуассоновские случайные входы с выходами образца."""
        now = time.time()
        if self.dry_run:
            if self.paper:
                self._manage_paper(tick, now)
                return
            if self.paper_pending:
                age = now - self._paper_placed_at
                if (
                    self.bracket_ttl_seconds > 0
                    and age > self.bracket_ttl_seconds
                ):
                    self._cancel_all_pending("ttl")
                else:
                    self._check_paper_trigger(tick, now)
                    return
        else:
            if self._manage_open(tick):
                return
            if self.pending_orders():
                placed_at = float(
                    (self.state.get("pending") or {}).get("placed_at", 0.0) or 0.0
                )
                if (
                    self.bracket_ttl_seconds > 0
                    and placed_at > 0
                    and now - placed_at > self.bracket_ttl_seconds
                ):
                    self._cancel_all_pending("ttl")
                return

        # Те же skip_hours, что у образца: вне сессии новых входов нет.
        if not self._session_ok(tick):
            self._log_skip("вне сессии", {})
            return

        if self._next_random_ts <= 0:
            self._schedule_random(now)
            return
        if now < self._next_random_ts:
            return

        spread = self._spread_points(tick)
        if spread > self.max_spread_points:
            self._log_skip(
                f"спред {spread:.0f} > {self.max_spread_points:.0f}", {}
            )
            self._next_random_ts = now + 5.0
            return
        if self.news_filter:
            why = self._news_blocked(now)
            if why:
                self._log_skip(why, {})
                self._next_random_ts = now + 30.0
                return

        ok, why = self._can_enter(now)
        if not ok:
            self._log_skip(why, {})
            self._next_random_ts = now + 5.0
            return

        sides = [
            side
            for side, allowed in (("buy", self.allow_buy), ("sell", self.allow_sell))
            if allowed
        ]
        if not sides:
            return
        side = self._random_rng.choice(sides)
        details = {
            "spread": spread,
            "mom": self._momentum_points(),
            "trend": "random",
        }
        gate = (side, "", details)
        if self.dry_run:
            prices, why, details = self._bracket_prices(tick, gate)
            if not prices:
                self._log_skip(why, details)
                self._next_random_ts = now + 5.0
                return
            self._place_paper_pending(prices, details, now)
        else:
            if not self._place_bracket(tick, gate):
                self._next_random_ts = now + 5.0
                return
        self.log(
            f"[RANDOM] {side.upper()} · образец {self.random_like} · "
            f"{self.random_rate_per_hour:.1f} вход/ч · seed {self.random_seed}"
        )
        self._schedule_random(now)

    def _paper_triggered(self, tick, pending: dict) -> list[str]:
        triggered: list[str] = []
        is_limit = self._is_limit_entry()
        if "buy" in pending:
            level = float(pending["buy"]["price"])
            hit = float(tick.ask) <= level if is_limit else float(tick.ask) >= level
            if hit:
                triggered.append("buy")
        if "sell" in pending:
            level = float(pending["sell"]["price"])
            hit = float(tick.bid) >= level if is_limit else float(tick.bid) <= level
            if hit:
                triggered.append("sell")
        return triggered

    def _check_paper_trigger(self, tick, now: float) -> None:
        pending = self.paper_pending or {}
        triggered = self._paper_triggered(tick, pending)
        if not triggered:
            return

        # Имитация задержки исполнения: после срабатывания цены ждём и
        # перечитываем тик. За это время цена может уйти — как на реале.
        if self.sim_delay_ms > 0:
            time.sleep(min(self.sim_delay_ms, 3000) / 1000.0)
            fresh = get_tick(self.symbol)
            if fresh is not None:
                tick = self._sim_tick(fresh)
                triggered = self._paper_triggered(tick, pending)
                if not triggered:
                    return

        if len(triggered) > 1:
            side = "buy" if self._momentum_points() >= 0 else "sell"
        else:
            side = triggered[0]
        level = pending[side]
        level_price = float(level["price"])
        slip = self.sim_entry_slip_points * self.point
        if side == "buy":
            if self.entry_mode == "limit":
                price = min(float(tick.ask), level_price) + slip
            else:
                price = max(float(tick.ask), level_price + slip)
        else:
            if self.entry_mode == "limit":
                price = max(float(tick.bid), level_price) - slip
            else:
                price = min(float(tick.bid), level_price - slip)
        self.paper_pending = None
        meta = dict(self._paper_meta.get(side) or {})
        fill_ms = int(now * 1000)
        requested = float(meta.get("requested_price") or level_price)
        slip = (price - requested) / self.point * (1.0 if side == "buy" else -1.0)
        spread_fill = self._spread_points(tick)
        self._open_paper(
            side,
            price,
            float(level["sl"]),
            now,
            meta=meta,
            fill_ms=fill_ms,
            slippage=slip,
            spread_fill=spread_fill,
        )

    def _open_paper(
        self,
        side: str,
        price: float,
        sl: float,
        now: float,
        meta: dict | None = None,
        fill_ms: int = 0,
        slippage: float = 0.0,
        spread_fill: float = 0.0,
    ) -> None:
        lot = self._lot()
        self._paper_seq += 1
        key = f"paper-{self._paper_seq}"
        meta = meta or {}
        self.paper[key] = {
            "side": side,
            "entry": price,
            "initial_sl": sl,
            "sl": sl,
            "opened_at": now,
            "lot": lot,
            "signal_ts_msc": int(meta.get("signal_ts_msc") or 0),
            "order_sent_ts_msc": int(meta.get("order_sent_ts_msc") or 0),
            "fill_ts_msc": fill_ms,
            "latency_ms": (
                fill_ms - int(meta.get("order_sent_ts_msc") or 0)
                if meta.get("order_sent_ts_msc")
                else 0
            ),
            "requested_price": float(meta.get("requested_price") or price),
            "slippage_points": round(slippage, 1),
            "spread_at_signal": float(meta.get("spread_at_signal") or 0.0),
            "spread_at_fill": round(spread_fill, 1),
            "mfe": 0.0,
            "mae": 0.0,
        }
        self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
        self.state["last_entry_ts"] = now
        self.state["cooldown_until"] = now + self.cooldown_seconds
        self._save_state()
        self.log(
            f"[DRY] ОТКРЫТ {side.upper()} {lot:g} @ {price:.2f} "
            f"SL {sl:.2f} (TP нет) (#{key})"
        )
        st = self.paper[key]
        self.journal(
            "paper_open",
            side=side,
            price=price,
            sl=sl,
            ticket=key,
            lot=lot,
            note="stop trigger, no tp",
            signal_ts_msc=st["signal_ts_msc"],
            order_sent_ts_msc=st["order_sent_ts_msc"],
            fill_ts_msc=st["fill_ts_msc"],
            latency_ms=st["latency_ms"],
            requested_price=st["requested_price"],
            fill_price=price,
            slippage_points=st["slippage_points"],
            spread_at_signal=st["spread_at_signal"],
            spread_at_fill=st["spread_at_fill"],
        )

    def _manage_paper(self, tick, now: float) -> None:
        news_title = self._news_flatten_window(now)
        if news_title:
            self.log(f"[DRY] закрываю перед новостью: {news_title}")
            for key, st in list(self.paper.items()):
                side = st["side"]
                price = float(tick.bid) if side == "buy" else float(tick.ask)
                self._close_paper(
                    key, st, self._sim_exit_price(side, price), "NEWS"
                )
            return
        for key, st in list(self.paper.items()):
            side = st["side"]
            entry = float(st["entry"])
            price = float(tick.bid) if side == "buy" else float(tick.ask)
            profit_pts = (price - entry) / self.point
            if side == "sell":
                profit_pts = -profit_pts
            st["mfe"] = max(float(st.get("mfe", 0.0) or 0.0), profit_pts)
            st["mae"] = min(float(st.get("mae", 0.0) or 0.0), profit_pts)
            age = now - float(st["opened_at"])

            # Стоп-лосс.
            sl = float(st["sl"])
            slip = self.sim_exit_slip_points * self.point
            if side == "buy":
                if price <= sl:
                    self._close_paper(key, st, min(price, sl - slip), "SL")
                    continue
            else:
                if price >= sl:
                    self._close_paper(key, st, max(price, sl + slip), "SL")
                    continue

            # Безубыток (0 = выключено).
            if self.be_trigger_points > 0 and profit_pts >= self.be_trigger_points:
                if side == "buy":
                    candidate = entry + self.be_buffer_points * self.point
                else:
                    candidate = entry - self.be_buffer_points * self.point
                if self._better_sl(side, candidate, float(st["sl"]), price):
                    st["sl"] = candidate
                    self.journal(
                        "paper_be",
                        side=side,
                        price=price,
                        sl=candidate,
                        ticket=key,
                        reason="BE",
                    )

            # Трейлинг (0 = выключено).
            if self.trail_start_points > 0 and profit_pts >= self.trail_start_points:
                if side == "buy":
                    candidate = price - self.trail_points * self.point
                else:
                    candidate = price + self.trail_points * self.point
                if self._better_sl(side, candidate, float(st["sl"]), price):
                    st["sl"] = candidate
                    self.journal(
                        "paper_trail",
                        side=side,
                        price=price,
                        sl=candidate,
                        ticket=key,
                        reason="TRAIL",
                    )

            # Забрали достаточно.
            if self.max_profit_points > 0 and profit_pts >= self.max_profit_points:
                self._close_paper(key, st, self._sim_exit_price(side, price), "PROFIT")
                continue

            # Импульс развернулся, а прибыль есть.
            mom = self._momentum_points()
            if self.fade_points > 0 and profit_pts > 0 and (
                (side == "buy" and mom <= -self.fade_points)
                or (side == "sell" and mom >= self.fade_points)
            ):
                self._close_paper(key, st, self._sim_exit_price(side, price), "FADE")
                continue

            # Нет прогресса.
            if (
                self.stall_seconds > 0
                and age >= self.stall_seconds
                and profit_pts < self.stall_min_points
            ):
                self._close_paper(key, st, self._sim_exit_price(side, price), "STALL")
                continue

            # Максимальное удержание.
            if self.max_hold_seconds > 0 and age >= self.max_hold_seconds:
                self._close_paper(key, st, self._sim_exit_price(side, price), "TIME")

    def _close_paper(self, key: str, st: dict, price: float, reason: str) -> None:
        side = st["side"]
        entry = float(st["entry"])
        lot = float(st["lot"])
        sign = 1.0 if side == "buy" else -1.0
        profit = (price - entry) * sign * self.contract * lot
        profit -= self.sim_commission_usd
        if reason == "SL" and profit > 0:
            reason = "TRAIL"
        self.paper.pop(key, None)
        now = time.time()
        cooldown = (
            self.cooldown_after_loss_seconds if profit < 0 else self.cooldown_seconds
        )
        pause = now + cooldown
        self.state["day_pnl"] = float(self.state.get("day_pnl", 0.0) or 0.0) + profit
        if profit < 0:
            self.state["loss_streak"] = int(self.state.get("loss_streak", 0)) + 1
        else:
            self.state["loss_streak"] = 0
        if (
            self.max_consecutive_losses > 0
            and int(self.state.get("loss_streak", 0)) >= self.max_consecutive_losses
            and self.loss_streak_pause_minutes > 0
        ):
            streak = int(self.state.get("loss_streak", 0))
            pause = max(pause, now + self.loss_streak_pause_minutes * 60)
            self.state["loss_streak"] = 0
            self.log(
                f"серия {streak} убытков подряд — пауза "
                f"{self.loss_streak_pause_minutes:.0f} мин"
            )
        self.state["cooldown_until"] = pause
        self._save_state()
        sign_text = "+" if profit >= 0 else ""
        self.log(
            f"[DRY] ЗАКРЫТО #{key} {side.upper()} по {reason} @ {price:.2f} "
            f"{sign_text}{profit:.2f} $"
        )
        self.journal(
            "paper_close",
            side=side,
            price=price,
            sl=st.get("sl"),
            ticket=key,
            lot=lot,
            reason=reason,
            profit=f"{profit:.2f}",
            note=f"entry={entry:.2f}",
            signal_ts_msc=st.get("signal_ts_msc", ""),
            order_sent_ts_msc=st.get("order_sent_ts_msc", ""),
            fill_ts_msc=st.get("fill_ts_msc", ""),
            latency_ms=st.get("latency_ms", ""),
            requested_price=st.get("requested_price", ""),
            fill_price=entry,
            slippage_points=st.get("slippage_points", ""),
            spread_at_signal=st.get("spread_at_signal", ""),
            spread_at_fill=st.get("spread_at_fill", ""),
            exit_reason=reason,
            mfe_points=round(float(st.get("mfe", 0.0) or 0.0), 1),
            mae_points=round(float(st.get("mae", 0.0) or 0.0), 1),
        )
        self.notify_trade(
            f"{'✅' if profit >= 0 else '❌'} MICRO {side.upper()} закрыта по {reason}\n"
            f"{sign_text}{profit:.2f} $"
        )

    # --- закрытие реальных позиций -----------------------------------------
    def _position_deals(self, ticket: int) -> list:
        for _ in range(5):
            try:
                deals = mt5.history_deals_get(position=int(ticket))
            except Exception:  # noqa: BLE001
                deals = None
            if deals:
                return list(deals)
            time.sleep(0.2)
        return []

    def _side_from_deals(self, deals: list) -> str:
        for deal in deals:
            if int(getattr(deal, "entry", -1)) == mt5.DEAL_ENTRY_IN:
                return (
                    "buy"
                    if int(getattr(deal, "type", -1)) == mt5.DEAL_TYPE_BUY
                    else "sell"
                )
        for deal in deals:
            if int(getattr(deal, "type", -1)) == mt5.DEAL_TYPE_SELL:
                return "buy"
            if int(getattr(deal, "type", -1)) == mt5.DEAL_TYPE_BUY:
                return "sell"
        return ""

    def _on_closed(self, ticket: int) -> None:
        state = self.state["positions"].pop(str(ticket), None)
        deals = self._position_deals(ticket)
        profit = sum(
            float(getattr(deal, "profit", 0.0))
            + float(getattr(deal, "swap", 0.0))
            + float(getattr(deal, "commission", 0.0))
            for deal in deals
        )
        reason = "OTHER"
        out_entries = {
            mt5.DEAL_ENTRY_OUT,
            getattr(mt5, "DEAL_ENTRY_INOUT", -1),
            getattr(mt5, "DEAL_ENTRY_OUT_BY", -1),
        }
        for deal in deals:
            if int(getattr(deal, "entry", -1)) not in out_entries:
                continue
            deal_reason = int(getattr(deal, "reason", -1))
            if deal_reason == getattr(mt5, "DEAL_REASON_SL", -100):
                reason = "SL"
            elif deal_reason == getattr(mt5, "DEAL_REASON_TP", -100):
                reason = "TP"
            elif deal_reason == getattr(mt5, "DEAL_REASON_SO", -100):
                reason = "SO"
        if state and state.get("close_reason") and reason == "OTHER":
            reason = str(state["close_reason"])
        if reason == "SL" and profit > 0:
            reason = "TRAIL"

        side = str(state.get("side") or "") if state else ""
        if side not in ("buy", "sell"):
            side = self._side_from_deals(deals)
        entry = float(state.get("entry") or 0.0) if state else 0.0
        initial_sl = float(state.get("initial_sl") or 0.0) if state else 0.0
        lot = float(state.get("lot") or 0.0) if state else 0.0
        risk_money = abs(entry - initial_sl) * self.contract * lot
        result_r = profit / risk_money if risk_money > 0 else 0.0

        now = time.time()
        cooldown = (
            self.cooldown_after_loss_seconds if profit < 0 else self.cooldown_seconds
        )
        pause = now + cooldown
        self.state["day_pnl"] = float(self.state.get("day_pnl", 0.0) or 0.0) + profit
        if profit < 0:
            self.state["loss_streak"] = int(self.state.get("loss_streak", 0)) + 1
        else:
            self.state["loss_streak"] = 0
        if (
            self.max_consecutive_losses > 0
            and int(self.state.get("loss_streak", 0)) >= self.max_consecutive_losses
            and self.loss_streak_pause_minutes > 0
        ):
            streak = int(self.state.get("loss_streak", 0))
            pause = max(pause, now + self.loss_streak_pause_minutes * 60)
            self.state["loss_streak"] = 0
            self.log(
                f"серия {streak} убытков подряд — пауза "
                f"{self.loss_streak_pause_minutes:.0f} мин"
            )
        self.state["cooldown_until"] = pause
        self._save_state()

        sign = "+" if profit >= 0 else ""
        self.log(
            f"ЗАКРЫТО #{ticket}: {side.upper() or '?'} по {reason} "
            f"{sign}{profit:.2f} $ ({sign}{result_r:.2f}R)"
        )
        self.journal(
            "close",
            side=side,
            price=entry,
            ticket=ticket,
            lot=lot,
            reason=reason,
            profit=f"{profit:.2f}",
            note=f"r={result_r:.2f}",
            signal_ts_msc=(state or {}).get("signal_ts_msc", ""),
            order_sent_ts_msc=(state or {}).get("order_sent_ts_msc", ""),
            fill_ts_msc=(state or {}).get("fill_ts_msc", ""),
            latency_ms=(state or {}).get("latency_ms", ""),
            requested_price=(state or {}).get("requested_price", ""),
            fill_price=entry,
            slippage_points=(state or {}).get("slippage_points", ""),
            spread_at_signal=(state or {}).get("spread_at_signal", ""),
            spread_at_fill=(state or {}).get("spread_at_fill", ""),
            exit_reason=reason,
            mfe_points=round(float((state or {}).get("mfe", 0.0) or 0.0), 1),
            mae_points=round(float((state or {}).get("mae", 0.0) or 0.0), 1),
        )
        self.notify_trade(
            f"{'✅' if profit >= 0 else '❌'} MICRO {side.upper() or '?'} закрыта по {reason}\n"
            f"{sign}{profit:.2f} $ ({sign}{result_r:.2f}R)"
        )

    def _sync_closed(self, positions: dict) -> None:
        current = set(positions)
        for ticket in sorted(self._known_positions - current):
            self._on_closed(ticket)
        self._known_positions = current

    def _register(self, positions: dict, count_new: bool = True) -> None:
        changed = False
        for ticket, pos in positions.items():
            key = str(ticket)
            if key in self.state["positions"]:
                continue
            side = self._pos_side(pos)
            entry = float(pos.price_open)
            sl = float(pos.sl or 0.0)
            if sl <= 0:
                if self._is_limit_entry():
                    sl_dist = self.limit_sl_points * self.point
                else:
                    sl_dist = (
                        self.trigger_points + self.sl_offset_points
                    ) * self.point
                sl_dist = max(sl_dist, self._min_stop_price())
                sl = entry - sl_dist if side == "buy" else entry + sl_dist
                self._modify(pos, sl, "ATTACH")
            meta = self._pending_meta.get(side) or (
                (self.state.get("pending") or {}).get("meta") or {}
            ).get(side) or {}
            fill_ms = int(
                getattr(pos, "time_msc", 0)
                or (int(getattr(pos, "time", 0) or 0) * 1000)
            )
            sent_ms = int(meta.get("order_sent_ts_msc") or 0)
            requested = float(meta.get("requested_price") or 0.0)
            slip = 0.0
            if requested > 0:
                slip = (entry - requested) / self.point * (1.0 if side == "buy" else -1.0)
            spread_fill = self._spread_points(get_tick(self.symbol))
            self.state["positions"][key] = {
                "side": side,
                "entry": entry,
                "initial_sl": sl,
                "sl": sl,
                "opened_at": int(getattr(pos, "time", 0) or time.time()),
                "lot": float(getattr(pos, "volume", self.lot) or self.lot),
                "source": "fill" if count_new else "adopt",
                "signal_ts_msc": int(meta.get("signal_ts_msc") or 0),
                "order_sent_ts_msc": sent_ms,
                "fill_ts_msc": fill_ms,
                "latency_ms": (fill_ms - sent_ms) if sent_ms and fill_ms else 0,
                "requested_price": requested,
                "slippage_points": round(slip, 1),
                "spread_at_signal": float(meta.get("spread_at_signal") or 0.0),
                "spread_at_fill": round(spread_fill, 1),
                "mfe": 0.0,
                "mae": 0.0,
            }
            if count_new:
                self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
                self.state["last_entry_ts"] = time.time()
            changed = True
            self.log(
                f"ПОЗИЦИЯ #{ticket}: {side.upper()} {pos.volume} @ {entry:.2f} "
                f"SL {sl:.2f} (TP нет)"
            )
            st = self.state["positions"][key]
            self.journal(
                "open",
                side=side,
                price=entry,
                sl=sl,
                ticket=ticket,
                lot=pos.volume,
                note="stop filled" if count_new else "position detected",
                signal_ts_msc=st["signal_ts_msc"],
                order_sent_ts_msc=st["order_sent_ts_msc"],
                fill_ts_msc=st["fill_ts_msc"],
                latency_ms=st["latency_ms"],
                requested_price=st["requested_price"],
                fill_price=entry,
                slippage_points=st["slippage_points"],
                spread_at_signal=st["spread_at_signal"],
                spread_at_fill=st["spread_at_fill"],
            )
            self.notify_trade(
                f"⚡ MICRO {side.upper()} {pos.volume} {self.symbol} @ {entry:.2f}\n"
                f"SL {sl:.2f} · TP нет"
            )
        if changed:
            self._save_state()

    def _reconcile_state(self) -> None:
        current = set(self.positions())
        for key in list(self.state["positions"]):
            try:
                ticket = int(key)
            except (TypeError, ValueError):
                self.state["positions"].pop(key, None)
                continue
            if ticket not in current:
                self.log(f"состояние: позиция #{ticket} уже закрыта — сверяю")
                self._on_closed(ticket)
        self._known_positions = current

    # --- диагностика -------------------------------------------------------
    def _log_skip(self, why: str, details: dict) -> None:
        now = time.time()
        if now - self._last_skip_log < self.skip_log_seconds:
            return
        self._last_skip_log = now
        parts = [why]
        if details:
            if "spread" in details:
                parts.append(f"spread={details['spread']:.0f}")
            if "mom" in details:
                parts.append(f"mom={details['mom']:+.0f}")
            if "range" in details:
                parts.append(f"range={details['range']:.0f}")
            if "bar_range" in details:
                parts.append(f"bar={details['bar_range']:.0f}")
            if "move" in details:
                parts.append(
                    f"move={details['move']:+.0f}/{self.fast_move_seconds:.0f}s"
                )
            if "breakout_range" in details:
                parts.append(f"brk={details['breakout_range']:.0f}")
            if "prev_breakout_range" in details:
                parts.append(f"prev={details['prev_breakout_range']:.0f}")
            if "breakout_level" in details:
                parts.append(f"lvl={details['breakout_level']:.2f}")
            if details.get("trend"):
                parts.append(f"trend={details['trend']}")
            if details.get("buy_price"):
                parts.append(f"buy={details['buy_price']:.2f}")
            if details.get("sell_price"):
                parts.append(f"sell={details['sell_price']:.2f}")
        self.log("пропуск: " + " | ".join(parts))

    def _shadow_reason(self, tick, now: float) -> str:
        """Почему сигнал не превратился в сделку (для shadow-лога)."""
        if bool(self.state.get("day_blocked")):
            return "daily"
        if tick is not None and not self._session_ok(tick):
            return "skip_hours"
        if self.dry_run:
            if self.paper:
                return "position"
            if self.paper_pending:
                return "pending"
        else:
            if self.positions():
                return "position"
            if self.pending_orders():
                return "pending"
        ok, why = self._can_enter(now)
        return "" if ok else (why or "pause")

    def _shadow_record(self, tick, side: str | None, details: dict) -> None:
        """Пишет каждый сигнал, даже если сделка не открыта. Не влияет на логику."""
        if not self.shadow_enabled or not side or side == "both":
            return
        now_ms = int(time.time() * 1000)
        if now_ms - self._shadow_last.get(side, 0) < 5000:
            return
        self._shadow_last[side] = now_ms
        regime = self._regime() if self.entry_mode != "bracket" else {}
        row = {
            "ts_msc": now_ms,
            "variant": self.variant,
            "experiment_id": self.experiment_id,
            "side": side,
            "mid": f"{(float(tick.bid) + float(tick.ask)) / 2.0:.{self.digits}f}",
            "bid": f"{float(tick.bid):.{self.digits}f}",
            "ask": f"{float(tick.ask):.{self.digits}f}",
            "spread": f"{details.get('spread', self._spread_points(tick)):.0f}",
            "trend_state": str(details.get("trend") or regime.get("trend") or ""),
            "regime_range": f"{details.get('range', regime.get('range', 0.0)):.0f}",
            "momentum_points": f"{details.get('mom', self._momentum_points()):+.0f}",
            "skip_reason": self._shadow_reason(tick, time.time()),
        }
        new_file = not self.shadow_path.exists() or self.shadow_path.stat().st_size == 0
        try:
            with self.shadow_path.open("a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=SHADOW_COLUMNS)
                if new_file:
                    writer.writeheader()
                writer.writerow(row)
        except OSError as exc:
            self.log(f"shadow-лог не записан: {exc}")

    def _status(self, tick, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_status < self.status_seconds:
            return
        self._last_status = now
        mom = self._momentum_points()
        spread = self._spread_points(tick)
        trades = int(self.state.get("trades_today", 0))
        limit = f"/{self.max_trades_per_day}" if self.max_trades_per_day > 0 else ""
        if self.dry_run:
            if self.paper:
                st = next(iter(self.paper.values()))
                pos_text = f"позиция {st['side'].upper()}"
            elif self.paper_pending:
                parts = [
                    f"{name.upper()} {level['price']:.2f} (SL {level['sl']:.2f})"
                    for name, level in self.paper_pending.items()
                ]
                pos_text = "заявка " + " / ".join(parts)
            else:
                pos_text = "позиций 0"
        else:
            positions = self.positions()
            orders = self.pending_orders()
            pos_text = f"позиций {len(positions)} | заявок {len(orders)}"
        day_pnl = self._daily_pnl()
        blocked = " | СТОП ДНЯ" if self.state.get("day_blocked") else ""
        trend = ""
        if self.entry_mode != "bracket":
            regime = self._regime()
            trend = (
                f" | range {regime.get('range', 0):.0f} | "
                f"trend {regime.get('trend', '?')}"
            )
            if self.entry_mode == "breakout":
                trend += f" | brk {regime.get('breakout_range', 0):.0f}"
        self.log(
            f"mom {mom:+.0f} пт | spread {spread:.0f} | {pos_text} | "
            f"сделок {trades}{limit} | день {day_pnl:+.2f} ${blocked}{trend}"
        )

    # --- запуск ------------------------------------------------------------
    def startup(self) -> None:
        account = self.account
        mode = "DRY-RUN (ордера не отправляются)" if self.dry_run else "БОЕВОЙ"
        self.log("=" * 62)
        self.log("  GOLDBOT MICRO — быстрые сделки, SL у середины, без TP")
        self.log("=" * 62)
        if account is not None:
            self.log(
                f"  счёт {account.login} ({account.server}), баланс "
                f"{account.balance:.2f} {account.currency}, плечо 1:{account.leverage}"
            )
        self.log(f"  режим: {mode}")
        self.log(
            f"  эксперимент: {self.experiment_id} | вариант {self.variant} | "
            f"commit {self.git_commit}"
        )
        self.log(f"  shadow-лог: {self.shadow_path if self.shadow_enabled else 'выкл'}")
        if self.dry_run and (
            self.sim_spread_points > 0
            or self.sim_entry_slip_points > 0
            or self.sim_exit_slip_points > 0
            or self.sim_delay_ms > 0
            or self.sim_commission_usd > 0
        ):
            self.log(
                f"  СИМУЛЯЦИЯ: спред {self.sim_spread_points:.0f} пт | "
                f"вход +{self.sim_entry_slip_points:.0f} пт | "
                f"выход +{self.sim_exit_slip_points:.0f} пт | "
                f"задержка {self.sim_delay_ms} мс | "
                f"комиссия {self.sim_commission_usd:.2f} $/сделку"
            )
        if self.entry_mode == "adaptive":
            self.log(
                f"  вход: АДАПТИВНЫЙ (без фиксированных часов) — одна отложка "
                f"{self.trigger_points:.0f} пт по импульсу за "
                f"{self.momentum_seconds:.0f} с (>={self.momentum_min_points:.0f} пт) | "
                f"диапазон {self.regime_timeframe} {self.regime_minutes} бар: "
                f"{self.regime_min_range_points:.0f}–{self.regime_max_range_points:.0f} пт | "
                f"тренд EMA{self.trend_ema_period} "
                f"{'вкл' if self.trend_filter else 'выкл'} | TTL "
                f"{self.bracket_ttl_seconds:.0f} с"
            )
        elif self.entry_mode == "limit":
            self.log(
                f"  вход: ЛИМИТНЫЙ (V2) — BUY LIMIT на {self.limit_offset_points:.0f} пт "
                f"ниже середины / SELL LIMIT выше | SL {self.limit_sl_points:.0f} пт | "
                f"по тренду EMA{self.trend_ema_period} | диапазон "
                f"{self.regime_min_range_points:.0f}–{self.regime_max_range_points:.0f} пт | "
                f"TTL {self.bracket_ttl_seconds:.0f} с"
            )
        elif self.entry_mode == "breakout":
            self.log(
                f"  вход: ПРОБОЙ СЖАТИЯ (V4) — {self.breakout_bars} M1-баров, "
                f"диапазон {self.breakout_min_range_points:.0f}–"
                f"{self.breakout_max_range_points:.0f} пт, сжатие "
                f"{self.breakout_squeeze_ratio:.2f} | буфер "
                f"{self.breakout_buffer_points:.0f} пт | до уровня "
                f"≤{self.breakout_max_distance_points:.0f} пт | SL "
                f"{self.breakout_sl_points:.0f} пт | TTL "
                f"{self.bracket_ttl_seconds:.0f} с"
            )
        elif self.entry_mode == "random":
            self.log(
                f"  вход: СЛУЧАЙНЫЙ КОНТРОЛЬ (V5) — образец {self.random_like}, "
                f"тип {'LIMIT' if self.random_style == 'limit' else 'STOP'} | "
                f"{self.random_rate_per_hour:.1f} вход/ч | seed {self.random_seed}"
            )
        else:
            self.log(
                f"  вход: BUY STOP выше середины на {self.trigger_points:.0f} пт + "
                f"SELL STOP ниже середины на {self.trigger_points:.0f} пт; "
                "сработала одна — вторая снимается"
            )
        if self.max_profit_points > 0:
            tp_text = f"TP +{self.max_profit_points:.0f} пт"
        else:
            tp_text = "TP нет"
        be_text = (
            f"БУ при +{self.be_trigger_points:.0f} пт"
            if self.be_trigger_points > 0
            else "БУ выключен"
        )
        trail_text = (
            f"трейлинг с +{self.trail_start_points:.0f} пт по {self.trail_points:.0f} пт"
            if self.trail_start_points > 0
            else "трейлинг выключен"
        )
        exit_text = f"{tp_text} | {be_text} | {trail_text}"
        if self.entry_mode == "limit" or (
            self.entry_mode == "random" and self.random_style == "limit"
        ):
            sl_text = f"SL {self.limit_sl_points:.0f} пт от лимита, {exit_text}"
        elif self.entry_mode == "breakout":
            sl_text = f"SL {self.breakout_sl_points:.0f} пт от уровня пробоя, {exit_text}"
        else:
            sl_text = (
                f"SL у середины (за ценой {self.sl_offset_points:.0f} пт), {exit_text}"
            )
        self.log(f"  {sl_text}")
        anti_chase = []
        if self.max_bar_range_points > 0:
            anti_chase.append(
                f"свеча > {self.max_bar_range_points:.0f} пт"
            )
        if self.fast_move_max_points > 0:
            anti_chase.append(
                f"рывок > {self.fast_move_max_points:.0f} пт за "
                f"{self.fast_move_seconds:.0f} с"
            )
        if anti_chase:
            self.log("  анти-погоня: " + " | ".join(anti_chase))
        if self._is_limit_entry() and self.limit_momentum_min_points > 0:
            self.log(
                f"  лимит: импульс в сторону тренда ≥ "
                f"{self.limit_momentum_min_points:.0f} пт"
            )
        if self.news_filter:
            self.log(
                f"  новости: {','.join(self.news_impact) or 'любые'} "
                f"{','.join(self.news_currencies) or 'все валюты'} | блок "
                f"-{self.news_before_minutes:.0f}/+{self.news_after_minutes:.0f} мин | "
                f"закрытие за {self.news_flatten_minutes:.0f} мин"
            )
        close_parts = []
        if self.max_profit_points > 0:
            close_parts.append(f"прибыль +{self.max_profit_points:.0f} пт")
        else:
            close_parts.append("лимита прибыли нет")
        if self.fade_points > 0:
            close_parts.append(f"разворот импульса {self.fade_points:.0f} пт")
        else:
            close_parts.append("фейд выключен")
        if self.stall_seconds > 0:
            close_parts.append(
                f"без прогресса {self.stall_seconds:.0f} с / "
                f"{self.stall_min_points:.0f} пт"
            )
        if self.max_hold_seconds > 0:
            if self.max_hold_seconds >= 3600:
                hold_text = f"{self.max_hold_seconds / 3600:.1f} ч"
            else:
                hold_text = f"{self.max_hold_seconds:.0f} с"
            close_parts.append(f"максимум {hold_text}")
        else:
            close_parts.append("без ограничения времени")
        self.log("  закрытие: " + " | ".join(close_parts))
        pause_text = (
            "паузы нет"
            if self.cooldown_seconds <= 0 and self.cooldown_after_loss_seconds <= 0
            else f"пауза {self.cooldown_seconds:.0f} с "
            f"(после минуса {self.cooldown_after_loss_seconds:.0f} с)"
        )
        guard_parts = []
        if self.daily_loss_limit_usd > 0:
            guard_parts.append(f"стоп дня -{self.daily_loss_limit_usd:.2f} $")
        if self.daily_profit_target_usd > 0:
            guard_parts.append(f"цель дня +{self.daily_profit_target_usd:.2f} $")
        if self.max_consecutive_losses > 0 and self.loss_streak_pause_minutes > 0:
            guard_parts.append(
                f"пауза {self.loss_streak_pause_minutes:.0f} мин после "
                f"{self.max_consecutive_losses} минусов"
            )
        guard_text = " | ".join(guard_parts) if guard_parts else "дневных лимитов нет"
        self.log(f"  {pause_text} | {guard_text}")
        # Если включён фильтр часов (не только ночной перерыв 23,0) — показываем.
        if self.skip_hours != {23, 0}:
            allowed = sorted(set(range(24)) - self.skip_hours)
            hours_text = ", ".join(f"{h:02d}" for h in allowed)
            self.log(f"  торговые часы (сервер): {hours_text}")
        if self.state.get("day_blocked"):
            self.log(
                f"  ВНИМАНИЕ: день уже остановлен — "
                f"{self.state.get('day_block_reason')}. Сброс: --reset-day"
            )
        lot = self._lot()
        if self.entry_mode == "limit" or (
            self.entry_mode == "random" and self.random_style == "limit"
        ):
            risk_points = self.limit_sl_points
        elif self.entry_mode == "breakout":
            risk_points = self.breakout_sl_points
        else:
            risk_points = self.trigger_points + self.sl_offset_points
        risk_money = risk_points * self.point * self.contract * lot
        limit_text = (
            str(self.max_trades_per_day)
            if self.max_trades_per_day > 0
            else "без лимита"
        )
        self.log(
            f"  лот {lot:g} | magic {self.magic} | макс. спред "
            f"{self.max_spread_points:.0f} пт | сделок/день {limit_text}"
        )
        self.log(f"  риск на сделку ≈ {risk_money:.2f} $")
        if account is not None and float(account.balance) > 0 and risk_money > 0:
            pct = risk_money / float(account.balance) * 100
            if pct > 5.0:
                self.log(
                    f"  ВНИМАНИЕ: риск {pct:.1f}% баланса на сделку. Для микро-"
                    "скальпера уменьшите лот."
                )
        if self.stops_level > self.trigger_points:
            self.log(
                f"  ВНИМАНИЕ: брокер требует расстояние >= {self.stops_level} пт; "
                f"заявки будут ставиться на {self.stops_level} пт, а не "
                f"{self.trigger_points:.0f}"
            )
        self.log(f"  журнал: {self.journal_path}")
        self.log(f"  состояние: {self.state_path}")
        self.log("-" * 62)

        if self.cooldown_seconds <= 0 and self.cooldown_after_loss_seconds <= 0:
            # Старое состояние могло сохранить паузу — при нулевых паузах снимаем.
            self.state["cooldown_until"] = 0.0
            self._save_state()
        if self.dry_run:
            self.paper.clear()
            self.paper_pending = None
        else:
            self._reconcile_state()
            self._register(self.positions(), count_new=False)
            self._cancel_all_pending("startup")
        if self.entry_mode == "random" and self._next_random_ts <= 0:
            self._schedule_random(time.time())
        if self.entry_mode == "limit":
            entry_desc = f"лимит ±{self.limit_offset_points:.0f} пт"
        elif self.entry_mode == "breakout":
            entry_desc = f"пробой {self.breakout_bars} M1"
        elif self.entry_mode == "random":
            entry_desc = f"случайный, образец {self.random_like}"
        else:
            entry_desc = f"stop ±{self.trigger_points:.0f} пт"
        self.notify(
            "⚡ Микро-скальпер запущен\n"
            f"счёт {getattr(account, 'login', '?')} · {'DRY-RUN' if self.dry_run else 'БОЕВОЙ'}\n"
            f"лот {lot:g} · magic {self.magic} · вход {self.entry_mode} · "
            f"{entry_desc} от середины"
        )

    def _manage_open(self, tick) -> bool:
        """Ведёт открытую позицию. True — позиция есть и обработана."""
        if self.dry_run:
            if self.paper:
                self._manage_paper(tick, time.time())
            return bool(self.paper)
        positions = self.positions()
        self._sync_closed(positions)
        self._register(positions, count_new=True)
        if not positions:
            return False
        if self.pending_orders():
            self._cancel_all_pending("filled")
        if len(positions) > 1:
            positions = self._enforce_single(positions, tick)
        self._manage_real(positions, tick)
        return True

    def tick(self, force_status: bool = False) -> None:
        tick = self._sim_tick(get_tick(self.symbol))
        if not self._tick_fresh(tick):
            if time.time() - self._last_skip_log >= self.skip_log_seconds:
                self._last_skip_log = time.time()
                self.log("нет свежего тика MT5 — пропуск")
            return

        self._roll_day(tick)
        self._append_tick(tick)
        self._check_daily_guard()

        gate = None
        if self.entry_mode != "random" and self.shadow_enabled:
            gate = self._gate(tick)
            if gate[0]:
                self._shadow_record(tick, gate[0], gate[2])

        if bool(self.state.get("day_blocked")):
            # Дневной стоп/цель: позиции ведём, новых входов нет.
            if self.dry_run:
                if self.paper:
                    self._manage_paper(tick, time.time())
                self.paper_pending = None
            else:
                self._manage_open(tick)
                if self.pending_orders():
                    self._cancel_all_pending("daily guard")
            self._log_skip(
                str(self.state.get("day_block_reason") or "дневной лимит"), {}
            )
            self._status(tick, force=force_status)
            return

        if not self._session_ok(tick):
            # Вне сессии открытую позицию ведём, но новые заявки не ставим.
            if self.dry_run:
                if self.paper:
                    self._manage_paper(tick, time.time())
            elif not self._manage_open(tick):
                if self.pending_orders():
                    self._cancel_all_pending("session")
            self._log_skip("вне сессии: новых заявок нет", {})
            self._status(tick, force=force_status)
            return

        if self.entry_mode == "random":
            self._random_tick(tick)
            self._status(tick, force=force_status)
            return

        if self.dry_run:
            self._paper_tick(tick, gate)
        else:
            if not self._manage_open(tick):
                orders = self.pending_orders()
                if orders and self.bracket_ttl_seconds > 0:
                    placed_at = float(
                        (self.state.get("pending") or {}).get("placed_at", 0.0) or 0.0
                    )
                    if placed_at > 0 and time.time() - placed_at > self.bracket_ttl_seconds:
                        self._cancel_all_pending("ttl")
                        orders = {}
                if gate is None:
                    gate = self._gate(tick)
                if orders and gate[2].get("news"):
                    self._cancel_all_pending("news")
                    orders = {}
                if orders and gate[2].get("cancel"):
                    self._cancel_all_pending("gate")
                    orders = {}
                if orders and self.entry_mode != "bracket":
                    want = gate[0]
                    have = {self._order_side(order) for order in orders.values()}
                    if want and want not in have:
                        self._cancel_all_pending("bias flip")
                        orders = {}
                if len(orders) != self._expected_pending_count():
                    if orders:
                        self._cancel_all_pending("sync")
                    ok, why = self._can_enter(time.time())
                    if not ok:
                        self._log_skip(why, {})
                    else:
                        self._place_bracket(tick, gate)

        self._status(tick, force=force_status)

    def run(self) -> None:
        self.startup()
        self.log("цикл запущен")
        try:
            while True:
                started = time.time()
                try:
                    self.tick()
                except Exception as exc:  # noqa: BLE001 - процесс не должен падать
                    self.log(f"ОШИБКА: {type(exc).__name__}: {exc}")
                elapsed = time.time() - started
                time.sleep(max(0.05, self.poll_seconds - elapsed))
        except KeyboardInterrupt:
            self.log("остановлен пользователем")
