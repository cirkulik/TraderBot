"""Микро-скальпер: рыночные входы на коротком импульсе у середины свечи M1.

Идея: цена стоит около середины минутной свечи, затем за несколько секунд
уходит от неё на `trigger_points` с подтверждением импульса за
`momentum_seconds`. В этот момент входим по рынку, ставим крошечный стоп
(`sl_points`) и быстрый тейк (`tp_points`). Если импульс продолжается, тейк
отодвигается, стоп переводится в безубыток, и позиция держится ещё несколько
секунд — до затухания импульса, трейлинга или `max_hold_seconds`.

Отдельный процесс и свой magic (770003): не трогает исполнитель сигналов
(770001) и H1-скальпер (770002). По умолчанию только демо: реальный счёт
требует `micro.allow_live = true`.

Ключевой смысл — проверить идею на демо: такие сделки слишком малы для
исторического бэктеста, спред и проскальзывание решают всё.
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

        # --- вход ---
        self.candle_mode = str(sc.get("candle_mode", "prev")).strip().lower()
        if self.candle_mode not in ("prev", "forming"):
            self.candle_mode = "prev"
        self.candle_refresh_seconds = max(0.5, float(sc.get("candle_refresh_seconds", 3.0)))
        self.trigger_points = max(1.0, float(sc.get("trigger_points", 20)))
        self.max_trigger_points = max(
            self.trigger_points, float(sc.get("max_trigger_points", 80))
        )
        self.momentum_seconds = max(1.0, float(sc.get("momentum_seconds", 3.0)))
        self.min_move_points = max(1.0, float(sc.get("min_move_points", 15)))
        self.allow_buy = bool(sc.get("allow_buy", True))
        self.allow_sell = bool(sc.get("allow_sell", True))
        self.min_tp_spread_ratio = max(0.0, float(sc.get("min_tp_spread_ratio", 2.5)))

        # --- выход ---
        self.sl_points = max(1.0, float(sc.get("sl_points", 50)))
        self.tp_points = max(1.0, float(sc.get("tp_points", 70)))
        self.hold_trigger_points = max(0.0, float(sc.get("hold_trigger_points", 40)))
        self.hold_window_seconds = max(0.0, float(sc.get("hold_window_seconds", 6)))
        self.extension_points = max(0.0, float(sc.get("extension_points", 50)))
        self.be_points = max(0.0, float(sc.get("be_points", 5)))
        self.trail_start_points = max(0.0, float(sc.get("trail_start_points", 70)))
        self.trail_points = max(0.0, float(sc.get("trail_points", 30)))
        self.fade_points = max(0.0, float(sc.get("fade_points", 15)))
        self.max_hold_seconds = max(5.0, float(sc.get("max_hold_seconds", 60)))
        self.stall_seconds = max(0.0, float(sc.get("stall_seconds", 30)))
        self.stall_min_points = float(sc.get("stall_min_points", 5))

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
        self.mid = 0.0
        self.mid_at = 0.0
        self._ticks: deque[tuple[float, float]] = deque()
        self._known_positions: set[int] = set()
        self.paper: dict[str, dict] = {}
        self._paper_seq = 0
        self._last_status = 0.0
        self._last_skip_log = 0.0
        self._last_mid_error = 0.0
        self._last_spread_warn = 0.0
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

    @staticmethod
    def _pos_side(pos) -> str:
        return "buy" if int(pos.type) == mt5.POSITION_TYPE_BUY else "sell"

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

    def _market_ok(self, tick) -> bool:
        if tick is None or tick.time <= 0 or tick.bid <= 0 or tick.ask <= 0:
            return False
        now_server = time.time() + self.server_offset * 3600
        if now_server - float(tick.time) > 300:
            return False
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

    # --- рынок: тики, середина свечи, импульс ------------------------------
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

    def _refresh_mid(self, force: bool = False) -> None:
        now = time.time()
        if not force and self.mid > 0 and now - self.mid_at < self.candle_refresh_seconds:
            return
        try:
            if self.candle_mode == "forming":
                df = get_rates(self.symbol, "M1", 1)
            else:
                df = get_closed_rates(self.symbol, "M1", 2)
            if len(df) == 0:
                return
            row = df.iloc[-1]
            high = float(row["high"])
            low = float(row["low"])
            if high > 0 and low > 0 and high >= low:
                self.mid = (high + low) / 2.0
                self.mid_at = now
        except Exception as exc:  # noqa: BLE001 - котировки могут моргнуть
            if now - self._last_mid_error >= 60:
                self._last_mid_error = now
                self.log(f"середина M1 не обновлена: {type(exc).__name__}: {exc}")

    def _signal(self, tick) -> tuple[str | None, dict]:
        details = {
            "mid": self.mid,
            "mom": 0.0,
            "spread": self._spread_points(tick),
            "buy_dist": 0.0,
            "sell_dist": 0.0,
        }
        if self.mid <= 0:
            return None, details
        mom = self._momentum_points()
        details["mom"] = mom
        details["buy_dist"] = (float(tick.ask) - self.mid) / self.point
        details["sell_dist"] = (self.mid - float(tick.bid)) / self.point
        spread = details["spread"]
        if spread > self.max_spread_points:
            return None, details
        if self.tp_points < spread * self.min_tp_spread_ratio:
            return None, details
        if (
            self.allow_buy
            and self.trigger_points <= details["buy_dist"] <= self.max_trigger_points
            and mom >= self.min_move_points
        ):
            return "buy", details
        if (
            self.allow_sell
            and self.trigger_points <= details["sell_dist"] <= self.max_trigger_points
            and mom <= -self.min_move_points
        ):
            return "sell", details
        return None, details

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

    # --- открытие ----------------------------------------------------------
    def _open(self, side: str, tick, details: dict) -> None:
        lot = self._lot()
        price = float(tick.ask) if side == "buy" else float(tick.bid)
        min_stop = self._min_stop_price()
        sl_dist = max(self.sl_points * self.point, min_stop)
        tp_dist = max(self.tp_points * self.point, min_stop)
        if side == "buy":
            sl = price - sl_dist
            tp = price + tp_dist
        else:
            sl = price + sl_dist
            tp = price - tp_dist
        sl = round(sl, self.digits)
        tp = round(tp, self.digits)
        price = round(price, self.digits)
        now = time.time()

        if not self._margin_ok(side, price, lot):
            self._log_skip("не хватает свободной маржи", details)
            return

        note = (
            f"mid={details.get('mid', 0):.2f} mom={details.get('mom', 0):+.0f} "
            f"spread={details.get('spread', 0):.0f} trigger="
            f"{details.get('buy_dist' if side == 'buy' else 'sell_dist', 0):.0f}"
        )

        if self.dry_run:
            self._paper_seq += 1
            key = f"paper-{self._paper_seq}"
            self.paper[key] = {
                "side": side,
                "entry": price,
                "initial_sl": sl,
                "sl": sl,
                "tp": tp,
                "opened_at": now,
                "extended": False,
                "lot": lot,
            }
            self.state["last_entry_ts"] = now
            self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
            self.state["cooldown_until"] = now + self.cooldown_seconds
            self._save_state()
            self.log(
                f"[DRY] BUY {lot} @ {price:.2f} SL {sl:.2f} TP {tp:.2f} | {note}"
                if side == "buy"
                else f"[DRY] SELL {lot} @ {price:.2f} SL {sl:.2f} TP {tp:.2f} | {note}"
            )
            self.journal(
                "paper_open",
                side=side,
                price=price,
                sl=sl,
                tp=tp,
                ticket=key,
                lot=lot,
                note=note,
            )
            return

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": self.symbol,
            "volume": lot,
            "type": mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": self.deviation,
            "magic": self.magic,
            "comment": f"micro {side}"[:27],
            "type_filling": self._filling_mode(),
        }
        result = self._send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            self.state["last_entry_ts"] = now
            self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
            self.state["cooldown_until"] = now + self.cooldown_seconds
            self._save_state()
            ticket = int(getattr(result, "order", 0) or 0)
            self.log(
                f"ОТКРЫТ {side.upper()} {lot} @ {price:.2f} SL {sl:.2f} TP {tp:.2f} "
                f"#{ticket} | {note}"
            )
            self.journal(
                "open_request",
                side=side,
                price=price,
                sl=sl,
                tp=tp,
                ticket=ticket,
                lot=lot,
                note=note,
            )
            self.notify_trade(
                f"⚡ MICRO {side.upper()} {lot} {self.symbol} @ {price:.2f}\n"
                f"SL {sl:.2f} · TP {tp:.2f}"
            )
        else:
            code = getattr(result, "retcode", "?")
            comment = getattr(result, "comment", "")
            self.log(f"вход не отправлен: {code} {comment}")
            self.journal("open_error", side=side, price=price, note=f"{code} {comment}")

    # --- ведение позиций ---------------------------------------------------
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

    def _modify(self, pos, sl: float, tp: float, reason: str) -> bool:
        sl = round(sl, self.digits)
        tp = round(tp, self.digits)
        request = {
            "action": mt5.TRADE_ACTION_SLTP,
            "symbol": self.symbol,
            "position": int(pos.ticket),
            "sl": sl,
            "tp": tp,
            "magic": self.magic,
        }
        result = self._send(request)
        if result is not None and result.retcode == mt5.TRADE_RETCODE_DONE:
            self.log(f"#{pos.ticket} {reason}: SL {sl:.2f} TP {tp:.2f}")
            self.journal(
                "modify",
                side=self._pos_side(pos),
                sl=sl,
                tp=tp,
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

            # 1. Импульс продолжился — отодвигаем тейк и переводим стоп в БУ.
            if (
                not state.get("extended")
                and profit_pts >= self.hold_trigger_points
                and age <= self.hold_window_seconds
                and self._momentum_points() * (1 if side == "buy" else -1)
                >= self.min_move_points
            ):
                if side == "buy":
                    new_tp = entry + (self.tp_points + self.extension_points) * self.point
                    new_sl = entry + self.be_points * self.point
                else:
                    new_tp = entry - (self.tp_points + self.extension_points) * self.point
                    new_sl = entry - self.be_points * self.point
                if self._better_sl(side, new_sl, float(pos.sl or 0.0), price):
                    if self._modify(pos, new_sl, new_tp, "EXTEND"):
                        state["extended"] = True
                        state["sl"] = round(new_sl, self.digits)
                        state["tp"] = round(new_tp, self.digits)
                        self._save_state()

            # 2. Трейлинг после сильного продолжения.
            if state.get("extended") and profit_pts >= self.trail_start_points:
                if side == "buy":
                    candidate = price - self.trail_points * self.point
                else:
                    candidate = price + self.trail_points * self.point
                if self._better_sl(side, candidate, float(pos.sl or 0.0), price):
                    if self._modify(pos, candidate, float(pos.tp or 0.0), "TRAIL"):
                        state["sl"] = round(candidate, self.digits)
                        self._save_state()

            # 3. Импульс развернулся — забираем прибыль.
            mom = self._momentum_points()
            if state.get("extended") and (
                (side == "buy" and mom <= -self.fade_points)
                or (side == "sell" and mom >= self.fade_points)
            ):
                self._close_position(pos, tick, "FADE")
                continue

            # 4. Слишком долго висим без прогресса.
            if (
                not state.get("extended")
                and self.stall_seconds > 0
                and age >= self.stall_seconds
                and profit_pts < self.stall_min_points
            ):
                self._close_position(pos, tick, "STALL")
                continue

            # 5. Максимальное удержание.
            if age >= self.max_hold_seconds:
                self._close_position(pos, tick, "TIME")

    # --- бумажная торговля (dry-run) ---------------------------------------
    def _paper_tick(self, tick) -> None:
        now = time.time()
        for key, st in list(self.paper.items()):
            side = st["side"]
            entry = float(st["entry"])
            price = float(tick.bid) if side == "buy" else float(tick.ask)
            profit_pts = (price - entry) / self.point
            if side == "sell":
                profit_pts = -profit_pts
            age = now - float(st["opened_at"])

            # Брокерские SL/TP срабатывают раньше нашей логики.
            if side == "buy":
                if price <= float(st["sl"]):
                    self._close_paper(key, st, float(st["sl"]), "SL")
                    continue
                if price >= float(st["tp"]):
                    self._close_paper(key, st, float(st["tp"]), "TP")
                    continue
            else:
                if price >= float(st["sl"]):
                    self._close_paper(key, st, float(st["sl"]), "SL")
                    continue
                if price <= float(st["tp"]):
                    self._close_paper(key, st, float(st["tp"]), "TP")
                    continue

            if (
                not st.get("extended")
                and profit_pts >= self.hold_trigger_points
                and age <= self.hold_window_seconds
                and self._momentum_points() * (1 if side == "buy" else -1)
                >= self.min_move_points
            ):
                if side == "buy":
                    st["tp"] = entry + (self.tp_points + self.extension_points) * self.point
                    st["sl"] = entry + self.be_points * self.point
                else:
                    st["tp"] = entry - (self.tp_points + self.extension_points) * self.point
                    st["sl"] = entry - self.be_points * self.point
                st["extended"] = True
                self.log(
                    f"[DRY] #{key} EXTEND: SL {st['sl']:.2f} TP {st['tp']:.2f} "
                    f"(+{profit_pts:.0f} пт)"
                )
                self.journal(
                    "paper_extend",
                    side=side,
                    price=price,
                    sl=st["sl"],
                    tp=st["tp"],
                    ticket=key,
                    reason="EXTEND",
                )

            if st.get("extended") and profit_pts >= self.trail_start_points:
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

            mom = self._momentum_points()
            if st.get("extended") and (
                (side == "buy" and mom <= -self.fade_points)
                or (side == "sell" and mom >= self.fade_points)
            ):
                self._close_paper(key, st, price, "FADE")
                continue

            if (
                not st.get("extended")
                and self.stall_seconds > 0
                and age >= self.stall_seconds
                and profit_pts < self.stall_min_points
            ):
                self._close_paper(key, st, price, "STALL")
                continue

            if age >= self.max_hold_seconds:
                self._close_paper(key, st, price, "TIME")

        if self.paper:
            return
        ok, why = self._can_enter(now)
        if not ok:
            self._log_skip(why, {})
            return
        side, details = self._signal(tick)
        if side is None:
            self._log_skip("нет сигнала", details)
            return
        self._open(side, tick, details)

    def _close_paper(self, key: str, st: dict, price: float, reason: str) -> None:
        side = st["side"]
        entry = float(st["entry"])
        lot = float(st["lot"])
        sign = 1.0 if side == "buy" else -1.0
        profit = (price - entry) * sign * self.contract * lot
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
            tp=st.get("tp"),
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

    def _register(self, positions: dict) -> None:
        changed = False
        for ticket, pos in positions.items():
            key = str(ticket)
            if key in self.state["positions"]:
                continue
            side = self._pos_side(pos)
            entry = float(pos.price_open)
            sl = float(pos.sl or 0.0)
            tp = float(pos.tp or 0.0)
            if sl <= 0:
                sl_dist = max(self.sl_points * self.point, self._min_stop_price())
                sl = entry - sl_dist if side == "buy" else entry + sl_dist
            self.state["positions"][key] = {
                "side": side,
                "entry": entry,
                "initial_sl": sl,
                "sl": sl,
                "tp": tp,
                "opened_at": int(getattr(pos, "time", 0) or time.time()),
                "lot": float(getattr(pos, "volume", self.lot) or self.lot),
                "extended": False,
                "source": "adopt",
            }
            changed = True
            self.log(
                f"ПОЗИЦИЯ #{ticket}: {side.upper()} {pos.volume} @ {entry:.2f} "
                f"SL {sl:.2f} TP {tp:.2f}"
            )
            self.journal(
                "adopt",
                side=side,
                price=entry,
                sl=sl,
                tp=tp,
                ticket=ticket,
                lot=pos.volume,
                note="position detected",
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
            if details.get("mid"):
                parts.append(f"mid={details['mid']:.2f}")
            if "mom" in details:
                parts.append(f"mom={details['mom']:+.0f}")
            if "spread" in details:
                parts.append(f"spread={details['spread']:.0f}")
            if "buy_dist" in details:
                parts.append(f"buy={details['buy_dist']:+.0f}")
            if "sell_dist" in details:
                parts.append(f"sell={details['sell_dist']:+.0f}")
        self.log("пропуск: " + " | ".join(parts))

    def _status(self, tick, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_status < self.status_seconds:
            return
        self._last_status = now
        mom = self._momentum_points()
        spread = self._spread_points(tick)
        count = len(self.paper) if self.dry_run else len(self.positions())
        mid = f"{self.mid:.2f}" if self.mid > 0 else "-"
        trades = int(self.state.get("trades_today", 0))
        limit = f"/{self.max_trades_per_day}" if self.max_trades_per_day > 0 else ""
        self.log(
            f"mid {mid} | mom {mom:+.0f} пт | spread {spread:.0f} | "
            f"позиций {count} | сделок {trades}{limit}"
        )

    # --- запуск ------------------------------------------------------------
    def startup(self) -> None:
        account = self.account
        mode = "DRY-RUN (ордера не отправляются)" if self.dry_run else "БОЕВОЙ (демо)"
        self.log("=" * 62)
        self.log("  GOLDBOT MICRO — импульс у середины M1, крошечный стоп")
        self.log("=" * 62)
        if account is not None:
            self.log(
                f"  счёт {account.login} ({account.server}), баланс "
                f"{account.balance:.2f} {account.currency}, плечо 1:{account.leverage}"
            )
        self.log(f"  режим: {mode}")
        self.log(
            f"  вход: цена уходит от середины M1 ({self.candle_mode}) на "
            f"{self.trigger_points:.0f} пт + импульс {self.min_move_points:.0f} пт "
            f"за {self.momentum_seconds:.0f} с"
        )
        self.log(
            f"  выход: SL {self.sl_points:.0f} пт | TP {self.tp_points:.0f} пт | "
            f"продление при +{self.hold_trigger_points:.0f} пт за "
            f"{self.hold_window_seconds:.0f} с → TP +{self.extension_points:.0f} пт, БУ"
        )
        pause_text = (
            "паузы нет"
            if self.cooldown_seconds <= 0 and self.cooldown_after_loss_seconds <= 0
            else f"пауза {self.cooldown_seconds:.0f} с "
            f"(после минуса {self.cooldown_after_loss_seconds:.0f} с)"
        )
        self.log(
            f"  максимум держим {self.max_hold_seconds:.0f} с | без прогресса "
            f"{self.stall_seconds:.0f} с → выход | {pause_text}"
        )
        lot = self._lot()
        risk_money = self.sl_points * self.point * self.contract * lot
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
        if self.stops_level > self.sl_points:
            self.log(
                f"  ВНИМАНИЕ: брокер требует стоп ≥ {self.stops_level} пт; "
                f"фактический SL будет {self.stops_level} пт вместо {self.sl_points:.0f}"
            )
        self.log(f"  журнал: {self.journal_path}")
        self.log(f"  состояние: {self.state_path}")
        self.log("-" * 62)

        self._refresh_mid(force=True)
        if self.cooldown_seconds <= 0 and self.cooldown_after_loss_seconds <= 0:
            # Старое состояние могло сохранить паузу — при нулевых паузах снимаем.
            self.state["cooldown_until"] = 0.0
            self._save_state()
        if self.dry_run:
            self.paper.clear()
        else:
            self._reconcile_state()
            self._register(self.positions())
        self.notify(
            "⚡ Микро-скальпер запущен\n"
            f"счёт {getattr(account, 'login', '?')} · {'DRY-RUN' if self.dry_run else 'демо'}\n"
            f"лот {lot:g} · magic {self.magic} · SL {self.sl_points:.0f} пт · "
            f"TP {self.tp_points:.0f} пт"
        )

    def tick(self, force_status: bool = False) -> None:
        tick = get_tick(self.symbol)
        if tick is None or tick.time <= 0:
            if time.time() - self._last_skip_log >= self.skip_log_seconds:
                self._last_skip_log = time.time()
                self.log("нет тика MT5 — пропуск")
            return

        self._roll_day(tick)
        self._append_tick(tick)
        self._refresh_mid()

        if not self._market_ok(tick):
            self._log_skip("рынок закрыт / нет свежих котировок", {})
            return

        if self.dry_run:
            self._paper_tick(tick)
        else:
            positions = self.positions()
            self._sync_closed(positions)
            self._register(positions)
            self._manage_real(positions, tick)
            if not positions:
                ok, why = self._can_enter(time.time())
                if not ok:
                    self._log_skip(why, {})
                else:
                    side, details = self._signal(tick)
                    if side is None:
                        self._log_skip("нет сигнала", details)
                    else:
                        self._open(side, tick, details)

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
