"""Микро-скальпер: Buy Stop сверху, Sell Stop снизу, SL у середины, без TP.

Бот не угадывает направление. Он ставит две заявки на минимальный лот:
Buy Stop выше текущей цены и Sell Stop ниже. Какая первая сработает — та и
открывает позицию, вторая сразу снимается (OCO).

Стоп-лосс у обеих заявок стоит у середины — рядом с текущей ценой. Тейк-профита
нет: бот сам ведёт позицию — переводит стоп в безубыток, затем трейлит и
закрывает по рынку, когда импульс выдохся, прибыль достаточная или вышло время.

После закрытия позиции бот снова ставит пару заявок. Пауз и дневного лимита
по умолчанию нет.

Отдельный процесс и свой magic (770003): не трогает исполнитель сигналов
(770001) и H1-скальпер (770002). По умолчанию только демо: реальный счёт
требует `micro.allow_live = true`.
"""
from __future__ import annotations

import csv
import json
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

import MetaTrader5 as mt5

from .config import DEFAULT_CONFIG_PATH, ROOT
from .data import (
    ensure_symbol,
    get_account_info,
    get_closed_rates,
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

        # --- фильтр мёртвой свечи (дожи / внутренний бар / NR4) ---
        self.dead_candle_filter = bool(sc.get("dead_candle_filter", True))
        self.dead_candle_min_signals = max(
            1, int(sc.get("dead_candle_min_signals", 3))
        )
        self.dead_range_points = max(1.0, float(sc.get("dead_range_points", 100)))
        self.dead_body_ratio = max(0.0, float(sc.get("dead_body_ratio", 0.25)))
        self.dead_nr_period = max(2, int(sc.get("dead_nr_period", 4)))
        self.candle_refresh_seconds = max(
            0.5, float(sc.get("candle_refresh_seconds", 2.0))
        )

        # --- умный выход (без TP) ---
        self.be_trigger_points = max(0.0, float(sc.get("be_trigger_points", 40)))
        self.be_buffer_points = max(0.0, float(sc.get("be_buffer_points", 4)))
        self.trail_start_points = max(0.0, float(sc.get("trail_start_points", 60)))
        self.trail_points = max(0.0, float(sc.get("trail_points", 30)))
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
        for path in (self.state_path, self.journal_path, self.log_path):
            path.parent.mkdir(parents=True, exist_ok=True)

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
        self._ticks: deque[tuple[float, float]] = deque()
        self._known_positions: set[int] = set()
        self.paper: dict[str, dict] = {}
        self.paper_pending: dict[str, dict] | None = None
        self._paper_seq = 0
        self._last_status = 0.0
        self._last_skip_log = 0.0
        self._regime_dead = False
        self._regime_known = False
        self._regime_details: dict = {}
        self._candle_checked_at = 0.0
        self._last_candle_error = 0.0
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
            self._save_state()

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

    # --- мёртвая свеча -----------------------------------------------------
    def _dead_candle_state(self) -> tuple[bool, dict]:
        """Последняя закрытая M1: дожи, узкий диапазон, внутренний бар, NR, хвосты.

        Возвращает (dead, details). Если данных нет, фильтр не блокирует
        торговлю — лучше пропустить проверку, чем остановить бота.
        """
        if not self.dead_candle_filter:
            return False, {}

        now = time.time()
        if (
            self._regime_known
            and now - self._candle_checked_at < self.candle_refresh_seconds
        ):
            return self._regime_dead, dict(self._regime_details)

        need = max(6, self.dead_nr_period + 2)
        try:
            df = get_closed_rates(self.symbol, "M1", need)
        except Exception as exc:  # noqa: BLE001 - без M1 бот продолжает работать
            if now - self._last_candle_error >= 60.0:
                self._last_candle_error = now
                self.log(f"свечной фильтр: нет M1 ({exc}) — проверка пропущена")
            return False, {}

        if len(df) < 2:
            return False, {}

        last = df.iloc[-1]
        prev = df.iloc[-2]
        high = float(last["high"])
        low = float(last["low"])
        open_ = float(last["open"])
        close = float(last["close"])

        rng = high - low
        body = abs(close - open_)
        upper = high - max(open_, close)
        lower = min(open_, close) - low
        range_pts = rng / self.point if self.point else 0.0
        body_ratio = body / rng if rng > 0 else 0.0

        signals: list[str] = []
        if body_ratio <= self.dead_body_ratio:
            signals.append("дожи")
        if range_pts < self.dead_range_points:
            signals.append("узкая")
        if high <= float(prev["high"]) and low >= float(prev["low"]):
            signals.append("внутри")
        nr_ranges = [
            float(df.iloc[i]["high"]) - float(df.iloc[i]["low"])
            for i in range(max(0, len(df) - self.dead_nr_period), len(df))
        ]
        if nr_ranges and rng <= min(nr_ranges) + 1e-12:
            signals.append("NR")
        if rng > 0 and upper > body and lower > body:
            signals.append("хвосты")

        dead = len(signals) >= self.dead_candle_min_signals
        details = {
            "candle_range": range_pts,
            "body_ratio": body_ratio,
            "signals": signals,
        }
        self._regime_dead = dead
        self._regime_details = details
        self._regime_known = True
        self._candle_checked_at = now
        return dead, dict(details)

    # --- заявки ------------------------------------------------------------
    def _expected_pending_count(self) -> int:
        return int(self.allow_buy) + int(self.allow_sell)

    def _bracket_prices(self, tick) -> tuple[dict | None, str, dict]:
        details = {
            "spread": self._spread_points(tick),
            "mom": self._momentum_points(),
        }
        if details["spread"] > self.max_spread_points:
            return None, f"спред {details['spread']:.0f} > {self.max_spread_points:.0f}", details

        dead, candle = self._dead_candle_state()
        if candle:
            details["candle_range"] = candle.get("candle_range", 0.0)
            details["body_ratio"] = candle.get("body_ratio", 0.0)
            details["signals"] = candle.get("signals", [])
        if dead:
            signals = ", ".join(candle.get("signals") or ["?"])
            return (
                None,
                f"мёртвая свеча M1: {signals} "
                f"(range {candle.get('candle_range', 0):.0f} пт, "
                f"body {candle.get('body_ratio', 0):.2f})",
                details,
            )

        # Обе отложки симметричны относительно середины: Buy Stop = mid + trigger,
        # Sell Stop = mid − trigger. Тогда зазор между заявками = 2*trigger,
        # а SL каждой заявки — на trigger + sl_offset от входа
        # (при 25/25 — ровно 0.50 $ и 0.50 $).
        half_spread = (float(tick.ask) - float(tick.bid)) / 2.0
        trigger = max(
            self.trigger_points * self.point,
            self.stops_level * self.point + 2 * self.point + half_spread,
        )
        sl_offset = self.sl_offset_points * self.point
        mid = (float(tick.bid) + float(tick.ask)) / 2.0
        min_stop = self._min_stop_price()
        prices: dict[str, dict] = {}
        if self.allow_buy:
            price = round(mid + trigger, self.digits)
            sl = round(min(mid - sl_offset, price - min_stop), self.digits)
            prices["buy"] = {"price": price, "sl": sl}
        if self.allow_sell:
            price = round(mid - trigger, self.digits)
            sl = round(max(mid + sl_offset, price + min_stop), self.digits)
            prices["sell"] = {"price": price, "sl": sl}
        if not prices:
            return None, "обе стороны выключены", details
        details["buy_price"] = prices.get("buy", {}).get("price", 0.0)
        details["sell_price"] = prices.get("sell", {}).get("price", 0.0)
        details["buy_sl"] = prices.get("buy", {}).get("sl", 0.0)
        details["sell_sl"] = prices.get("sell", {}).get("sl", 0.0)
        return prices, "", details

    def _place_bracket(self, tick) -> bool:
        prices, why, details = self._bracket_prices(tick)
        if not prices:
            self._log_skip(why, details)
            return False
        lot = self._lot()
        first = next(iter(prices.values()))
        if not self._margin_ok("buy", float(first["price"]), lot):
            self._log_skip("не хватает свободной маржи", details)
            return False

        placed: dict[str, int] = {}
        for side, level in prices.items():
            order_type = (
                mt5.ORDER_TYPE_BUY_STOP if side == "buy" else mt5.ORDER_TYPE_SELL_STOP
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
                "comment": f"micro {side} stop"[:27],
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": self._filling_mode(),
            }
            result = self._send(request)
            if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
                placed[side] = int(getattr(result, "order", 0) or 0)
            else:
                code = getattr(result, "retcode", "?")
                comment = getattr(result, "comment", "")
                self.log(f"{side.upper()} STOP не поставлен: {code} {comment}")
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

        self.state["pending"] = {
            "buy": placed.get("buy", 0),
            "sell": placed.get("sell", 0),
            "placed_at": time.time(),
        }
        self._save_state()
        buy = prices.get("buy", {})
        sell = prices.get("sell", {})
        self.log(
            f"BRACKET {lot:g}: BUY STOP {buy.get('price', 0):.2f} "
            f"(SL {buy.get('sl', 0):.2f}) | "
            f"SELL STOP {sell.get('price', 0):.2f} "
            f"(SL {sell.get('sl', 0):.2f}) | "
            f"spread {details.get('spread', 0):.0f} | mom {details.get('mom', 0):+.0f}"
        )
        self.journal(
            "bracket",
            side="both",
            price=buy.get("price", 0.0),
            sl=buy.get("sl", 0.0),
            lot=lot,
            note=(
                f"sell={sell.get('price', 0.0):.2f} "
                f"buy_sl={buy.get('sl', 0.0):.2f} sell_sl={sell.get('sl', 0.0):.2f} "
                f"spread={details.get('spread', 0):.0f}"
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
        for order in list(self.pending_orders().values()):
            self._cancel_order(order, reason)
        self.state["pending"] = {"buy": 0, "sell": 0, "placed_at": 0.0}
        self._save_state()

    # --- открытие/ведение реальных позиций ---------------------------------
    def _can_enter(self, now: float) -> tuple[bool, str]:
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
            current_sl = float(state.get("sl") or pos.sl or 0.0)

            # 1. Безубыток: прибыль достаточная — стоп в плюс.
            if profit_pts >= self.be_trigger_points:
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
            if profit_pts >= self.trail_start_points:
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
    def _paper_tick(self, tick) -> None:
        now = time.time()
        if self.paper:
            self._manage_paper(tick, now)
            if self.paper:
                return

        if self.paper_pending:
            self._check_paper_trigger(tick, now)
            return

        ok, why = self._can_enter(now)
        if not ok:
            self._log_skip(why, {})
            return
        prices, why, details = self._bracket_prices(tick)
        if not prices:
            self._log_skip(why, details)
            return
        self.paper_pending = prices
        buy = prices.get("buy", {})
        sell = prices.get("sell", {})
        self.log(
            f"[DRY] BRACKET BUY STOP {buy.get('price', 0):.2f} "
            f"(SL {buy.get('sl', 0):.2f}) | "
            f"SELL STOP {sell.get('price', 0):.2f} "
            f"(SL {sell.get('sl', 0):.2f}) | "
            f"spread {details.get('spread', 0):.0f} | mom {details.get('mom', 0):+.0f}"
        )
        self.journal(
            "paper_bracket",
            side="both",
            price=buy.get("price", 0.0),
            sl=buy.get("sl", 0.0),
            note=(
                f"sell={sell.get('price', 0.0):.2f} "
                f"sell_sl={sell.get('sl', 0.0):.2f} "
                f"spread={details.get('spread', 0):.0f}"
            ),
        )

    def _check_paper_trigger(self, tick, now: float) -> None:
        pending = self.paper_pending or {}
        triggered: list[str] = []
        if "buy" in pending and float(tick.ask) >= float(pending["buy"]["price"]):
            triggered.append("buy")
        if "sell" in pending and float(tick.bid) <= float(pending["sell"]["price"]):
            triggered.append("sell")
        if not triggered:
            return
        if len(triggered) > 1:
            side = "buy" if self._momentum_points() >= 0 else "sell"
        else:
            side = triggered[0]
        level = pending[side]
        price = float(tick.ask) if side == "buy" else float(tick.bid)
        self.paper_pending = None
        self._open_paper(side, price, float(level["sl"]), now)

    def _open_paper(self, side: str, price: float, sl: float, now: float) -> None:
        lot = self._lot()
        self._paper_seq += 1
        key = f"paper-{self._paper_seq}"
        self.paper[key] = {
            "side": side,
            "entry": price,
            "initial_sl": sl,
            "sl": sl,
            "opened_at": now,
            "lot": lot,
        }
        self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
        self.state["last_entry_ts"] = now
        self.state["cooldown_until"] = now + self.cooldown_seconds
        self._save_state()
        self.log(
            f"[DRY] ОТКРЫТ {side.upper()} {lot:g} @ {price:.2f} "
            f"SL {sl:.2f} (TP нет) (#{key})"
        )
        self.journal(
            "paper_open",
            side=side,
            price=price,
            sl=sl,
            ticket=key,
            lot=lot,
            note="stop trigger, no tp",
        )

    def _manage_paper(self, tick, now: float) -> None:
        for key, st in list(self.paper.items()):
            side = st["side"]
            entry = float(st["entry"])
            price = float(tick.bid) if side == "buy" else float(tick.ask)
            profit_pts = (price - entry) / self.point
            if side == "sell":
                profit_pts = -profit_pts
            age = now - float(st["opened_at"])

            # Стоп-лосс.
            if side == "buy":
                if price <= float(st["sl"]):
                    self._close_paper(key, st, float(st["sl"]), "SL")
                    continue
            else:
                if price >= float(st["sl"]):
                    self._close_paper(key, st, float(st["sl"]), "SL")
                    continue

            # Безубыток.
            if profit_pts >= self.be_trigger_points:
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

            # Трейлинг.
            if profit_pts >= self.trail_start_points:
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
                self._close_paper(key, st, price, "PROFIT")
                continue

            # Импульс развернулся, а прибыль есть.
            mom = self._momentum_points()
            if self.fade_points > 0 and profit_pts > 0 and (
                (side == "buy" and mom <= -self.fade_points)
                or (side == "sell" and mom >= self.fade_points)
            ):
                self._close_paper(key, st, price, "FADE")
                continue

            # Нет прогресса.
            if (
                self.stall_seconds > 0
                and age >= self.stall_seconds
                and profit_pts < self.stall_min_points
            ):
                self._close_paper(key, st, price, "STALL")
                continue

            # Максимальное удержание.
            if self.max_hold_seconds > 0 and age >= self.max_hold_seconds:
                self._close_paper(key, st, price, "TIME")

    def _close_paper(self, key: str, st: dict, price: float, reason: str) -> None:
        side = st["side"]
        entry = float(st["entry"])
        lot = float(st["lot"])
        sign = 1.0 if side == "buy" else -1.0
        profit = (price - entry) * sign * self.contract * lot
        if reason == "SL" and profit > 0:
            reason = "TRAIL"
        self.paper.pop(key, None)
        now = time.time()
        cooldown = (
            self.cooldown_after_loss_seconds if profit < 0 else self.cooldown_seconds
        )
        self.state["cooldown_until"] = now + cooldown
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
        self.state["cooldown_until"] = now + cooldown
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
                sl_dist = max(
                    (self.trigger_points + self.sl_offset_points) * self.point,
                    self._min_stop_price(),
                )
                sl = entry - sl_dist if side == "buy" else entry + sl_dist
                self._modify(pos, sl, "ATTACH")
            self.state["positions"][key] = {
                "side": side,
                "entry": entry,
                "initial_sl": sl,
                "sl": sl,
                "opened_at": int(getattr(pos, "time", 0) or time.time()),
                "lot": float(getattr(pos, "volume", self.lot) or self.lot),
                "source": "fill" if count_new else "adopt",
            }
            if count_new:
                self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
                self.state["last_entry_ts"] = time.time()
            changed = True
            self.log(
                f"ПОЗИЦИЯ #{ticket}: {side.upper()} {pos.volume} @ {entry:.2f} "
                f"SL {sl:.2f} (TP нет)"
            )
            self.journal(
                "open",
                side=side,
                price=entry,
                sl=sl,
                ticket=ticket,
                lot=pos.volume,
                note="stop filled" if count_new else "position detected",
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
            if details.get("buy_price"):
                parts.append(f"buy={details['buy_price']:.2f}")
            if details.get("sell_price"):
                parts.append(f"sell={details['sell_price']:.2f}")
        self.log("пропуск: " + " | ".join(parts))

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
                buy = self.paper_pending.get("buy", {})
                sell = self.paper_pending.get("sell", {})
                pos_text = (
                    f"заявки BUY {buy.get('price', 0):.2f} "
                    f"(SL {buy.get('sl', 0):.2f}) / "
                    f"SELL {sell.get('price', 0):.2f} "
                    f"(SL {sell.get('sl', 0):.2f})"
                )
            else:
                pos_text = "позиций 0"
        else:
            positions = self.positions()
            orders = self.pending_orders()
            pos_text = f"позиций {len(positions)} | заявок {len(orders)}"
        self.log(
            f"mom {mom:+.0f} пт | spread {spread:.0f} | {pos_text} | "
            f"сделок {trades}{limit}"
        )

    # --- запуск ------------------------------------------------------------
    def startup(self) -> None:
        account = self.account
        mode = "DRY-RUN (ордера не отправляются)" if self.dry_run else "БОЕВОЙ (демо)"
        self.log("=" * 62)
        self.log("  GOLDBOT MICRO — две отложки, SL у середины, без TP")
        self.log("=" * 62)
        if account is not None:
            self.log(
                f"  счёт {account.login} ({account.server}), баланс "
                f"{account.balance:.2f} {account.currency}, плечо 1:{account.leverage}"
            )
        self.log(f"  режим: {mode}")
        self.log(
            f"  вход: BUY STOP выше середины на {self.trigger_points:.0f} пт + "
            f"SELL STOP ниже середины на {self.trigger_points:.0f} пт; "
            "сработала одна — вторая снимается"
        )
        self.log(
            f"  SL у середины (за ценой {self.sl_offset_points:.0f} пт), TP нет | "
            f"БУ при +{self.be_trigger_points:.0f} пт | трейлинг с "
            f"+{self.trail_start_points:.0f} пт по {self.trail_points:.0f} пт"
        )
        if self.dead_candle_filter:
            self.log(
                f"  фильтр мёртвой свечи M1: ≥ {self.dead_candle_min_signals} "
                f"сигналов из дожи/узкой/внутри/NR{self.dead_nr_period}/хвостов "
                f"(дожи ≤ {self.dead_body_ratio:.2f}, "
                f"узкая < {self.dead_range_points:.0f} пт)"
            )
        else:
            self.log("  фильтр мёртвой свечи выключен")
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
        self.log(f"  {pause_text} | дневного лимита нет")
        lot = self._lot()
        risk_money = (
            (self.trigger_points + self.sl_offset_points) * self.point
        ) * self.contract * lot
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
                f"  ВНИМАНИЕ: брокер требует расстояние ≥ {self.stops_level} пт; "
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
        self.notify(
            "⚡ Микро-скальпер запущен\n"
            f"счёт {getattr(account, 'login', '?')} · {'DRY-RUN' if self.dry_run else 'демо'}\n"
            f"лот {lot:g} · magic {self.magic} · две отложки ±{self.trigger_points:.0f} пт от середины"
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
        tick = get_tick(self.symbol)
        if not self._tick_fresh(tick):
            if time.time() - self._last_skip_log >= self.skip_log_seconds:
                self._last_skip_log = time.time()
                self.log("нет свежего тика MT5 — пропуск")
            return

        self._roll_day(tick)
        self._append_tick(tick)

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

        if self.dry_run:
            self._paper_tick(tick)
        else:
            if not self._manage_open(tick):
                orders = self.pending_orders()
                if len(orders) != self._expected_pending_count():
                    if orders:
                        self._cancel_all_pending("sync")
                    ok, why = self._can_enter(time.time())
                    if not ok:
                        self._log_skip(why, {})
                    else:
                        self._place_bracket(tick)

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
