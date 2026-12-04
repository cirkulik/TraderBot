"""Проверка микро-скальпера перед реальным запуском.

Ничего не отправляет: только читает счёт, символ и проверяет будущие отложки
через MT5 order_check. Для `adaptive` проверяются обе стороны — бот может
выбрать любую. Запуск:

    py -3.13 preflight_micro.py
    py -3.13 preflight_micro.py --config config.json

Проверяет:
  * счёт: демо/реал, баланс, плечо, свободную маржу;
  * символ: спред, stops_level, min/step/max лота, контракт;
  * заявки: цену, SL, расстояние до рынка, маржу, ответ order_check;
  * типичные причины отказа: мало маржи, слишком близкий стоп, не тот лот.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

import MetaTrader5 as mt5

from goldbot.config import load_config
from goldbot.data import (
    connect,
    get_account_info,
    get_rates,
    get_symbol_info,
    get_tick,
    shutdown,
)


def _filling_mode(info) -> int:
    mask = int(getattr(info, "filling_mode", 0))
    if mask & 2:
        return mt5.ORDER_FILLING_IOC
    if mask & 1:
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN


def _round_lot(lot: float, info) -> float:
    step = float(info.volume_step or 0.01)
    min_lot = float(info.volume_min or step)
    max_lot = float(info.volume_max or lot)
    value = round(round(lot / step) * step, 8)
    return max(min_lot, min(value, max_lot))


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight микро-скальпера")
    parser.add_argument("--config", default=None, help="путь к config.json")
    parser.add_argument(
        "--terminal",
        default=None,
        help="путь к terminal64.exe (для нескольких терминалов)",
    )
    parser.add_argument(
        "--no-saved-account",
        action="store_true",
        help="не использовать data/account.json: взять счёт из указанного терминала",
    )
    parser.add_argument(
        "--entry-mode",
        choices=["bracket", "adaptive", "limit", "breakout"],
        default=None,
        help="проверить конкретный режим входа",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    sc = cfg.get("micro") or {}
    if args.entry_mode:
        sc = dict(sc)
        sc["entry_mode"] = args.entry_mode
    symbol = str(sc.get("symbol") or cfg.get("symbol") or "XAUUSD")
    terminal = args.terminal or (cfg.get("execution") or {}).get("terminal_path") or None

    try:
        connect(path=terminal, use_saved=not args.no_saved_account)
    except Exception as exc:  # noqa: BLE001
        print(f"MT5: {exc}")
        return 2

    critical = 0
    warnings = 0

    def bad(text: str) -> None:
        nonlocal critical
        critical += 1
        print(f"  [ОТКАЗ] {text}")

    def warn(text: str) -> None:
        nonlocal warnings
        warnings += 1
        print(f"  [ВНИМАНИЕ] {text}")

    account = get_account_info()
    info = get_symbol_info(symbol)
    tick = get_tick(symbol)

    print("=" * 64)
    print("  PREFLIGHT MICRO — проверка без отправки ордеров")
    print("=" * 64)

    if account is None:
        print("Нет данных счёта MT5.")
        shutdown()
        return 2

    real = int(getattr(account, "trade_mode", 2)) == int(
        getattr(mt5, "ACCOUNT_TRADE_MODE_REAL", 2)
    )
    print(
        f"  счёт {account.login} ({account.server}) · "
        f"{'РЕАЛЬНЫЙ' if real else 'демо'} · "
        f"баланс {account.balance:.2f} {account.currency} · "
        f"плечо 1:{account.leverage}"
    )
    print(
        f"  свободная маржа {account.margin_free:.2f} · "
        f"уровень {account.margin_level:.0f}% · "
        f"вход {sc.get('entry_mode', 'bracket')}"
    )

    if real and not bool(sc.get("allow_live", False)):
        bad("счёт реальный, а micro.allow_live = false — бот не запустится.")
    if real:
        warn("реальный счёт: комиссия и проскальзывание не учтены в журнале.")
    if account.leverage < 100:
        warn(
            f"плечо 1:{account.leverage}. При 1:100 два ордера 0.01 XAUUSD "
            "уже занимают ~70% баланса 100 $."
        )

    if info is None:
        bad(f"символ {symbol} не найден в Market Watch.")
        shutdown()
        return 2

    print(
        f"\n  {symbol}: point={info.point} digits={info.digits} "
        f"spread={info.spread} пт"
    )
    print(
        f"  stops_level={info.trade_stops_level} пт · "
        f"freeze_level={info.trade_freeze_level} пт · "
        f"contract={info.trade_contract_size:g}"
    )
    print(
        f"  volume min/step/max = {info.volume_min:g} / "
        f"{info.volume_step:g} / {info.volume_max:g}"
    )

    if tick is None or tick.ask <= 0 or tick.bid <= 0:
        bad("нет тика по символу.")
        shutdown()
        return 2

    spread_pts = (float(tick.ask) - float(tick.bid)) / float(info.point)
    max_spread = float(sc.get("max_spread_points", 18))
    print(f"  текущий spread={spread_pts:.0f} пт · лимит {max_spread:.0f} пт")
    if spread_pts > max_spread:
        warn("сейчас спред выше лимита — бот пропустит новые заявки.")

    lot = _round_lot(float(sc.get("lot", 0.01)), info)
    print(
        f"\n  лот: {lot:g} "
        f"(в конфиге {float(sc.get('lot', 0.01)):g}, "
        f"max_lot {float(sc.get('max_lot', 1.0)):g})"
    )
    if abs(lot - float(sc.get("lot", 0.01))) > 1e-9:
        warn("лот округлён брокером — проверьте volume_step/volume_min.")

    point = float(info.point)
    digits = int(info.digits)
    half_spread = (float(tick.ask) - float(tick.bid)) / 2.0
    stops = int(info.trade_stops_level or 0) * point
    mid = (float(tick.bid) + float(tick.ask)) / 2.0
    filling = _filling_mode(info)
    mode = str(sc.get("entry_mode", "bracket")).lower()

    if mode == "limit":
        offset = max(1.0, float(sc.get("limit_offset_points", 35))) * point
        sl_dist = max(offset, float(sc.get("limit_sl_points", 90)) * point)
        bracket = {
            "buy": {
                "price": round(mid - offset, digits),
                "sl": round(mid - offset - sl_dist, digits),
                "type": mt5.ORDER_TYPE_BUY_LIMIT,
            },
            "sell": {
                "price": round(mid + offset, digits),
                "sl": round(mid + offset + sl_dist, digits),
                "type": mt5.ORDER_TYPE_SELL_LIMIT,
            },
        }
        label = "LIMIT"
    elif mode == "breakout":
        bars = max(3, int(sc.get("breakout_bars", 5)))
        buffer = max(0.0, float(sc.get("breakout_buffer_points", 5))) * point
        sl_dist = max(point, float(sc.get("breakout_sl_points", 120)) * point)
        try:
            rates = get_rates(symbol, "M1", bars + 2)
            closed = rates.iloc[:-1]
            window = closed.tail(bars)
            high = float(window["high"].max())
            low = float(window["low"].min())
            print(
                f"\n  пробой: {bars} M1-баров, диапазон "
                f"{(high - low) / point:.0f} пт ({low:.2f}–{high:.2f})"
            )
        except Exception as exc:  # noqa: BLE001
            bad(f"не удалось получить M1 для расчёта пробоя: {exc}")
            high = mid + 50 * point
            low = mid - 50 * point
        bracket = {
            "buy": {
                "price": round(high + buffer, digits),
                "sl": round(high + buffer - sl_dist, digits),
                "type": mt5.ORDER_TYPE_BUY_STOP,
            },
            "sell": {
                "price": round(low - buffer, digits),
                "sl": round(low - buffer + sl_dist, digits),
                "type": mt5.ORDER_TYPE_SELL_STOP,
            },
        }
        label = "BREAKOUT"
    else:
        trigger = max(
            max(1.0, float(sc.get("trigger_points", 25))) * point,
            stops + 2 * point + half_spread,
        )
        sl_offset = max(0.0, float(sc.get("sl_offset_points", 25))) * point
        bracket = {
            "buy": {
                "price": round(mid + trigger, digits),
                "sl": round(mid - sl_offset, digits),
                "type": mt5.ORDER_TYPE_BUY_STOP,
            },
            "sell": {
                "price": round(mid - trigger, digits),
                "sl": round(mid + sl_offset, digits),
                "type": mt5.ORDER_TYPE_SELL_STOP,
            },
        }
        label = "STOP"

    print("\n  Будущие заявки:")
    margins = []
    for side, level in bracket.items():
        if mode == "breakout":
            # Stop за границей диапазона имеет смысл только по ту сторону рынка.
            if side == "buy" and level["price"] <= float(tick.ask):
                print(
                    f"    {side.upper():4} {label} {level['price']:.2f} — "
                    "цена уже выше уровня, заявка не нужна"
                )
                continue
            if side == "sell" and level["price"] >= float(tick.bid):
                print(
                    f"    {side.upper():4} {label} {level['price']:.2f} — "
                    "цена уже ниже уровня, заявка не нужна"
                )
                continue
        market = float(tick.ask) if side == "buy" else float(tick.bid)
        distance = abs(level["price"] - market) / point
        sl_distance = abs(level["price"] - level["sl"]) / point
        margin = mt5.order_calc_margin(
            mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL,
            symbol,
            lot,
            level["price"],
        )
        if margin is not None:
            margins.append(float(margin))
        print(
            f"    {side.upper():4} {label} {level['price']:.2f} "
            f"SL {level['sl']:.2f} · до рынка {distance:.1f} пт · "
            f"SL {sl_distance:.1f} пт · маржа {margin if margin is not None else '?'}"
        )
        if distance < stops:
            bad(
                f"{side}: до рынка {distance:.1f} пт меньше stops_level "
                f"{stops / point:.0f} пт — брокер отклонит заявку."
            )

        request = {
            "action": mt5.TRADE_ACTION_PENDING,
            "symbol": symbol,
            "volume": lot,
            "type": level["type"],
            "price": level["price"],
            "sl": level["sl"],
            "tp": 0.0,
            "deviation": int(sc.get("deviation_points", 20)),
            "magic": int(sc.get("magic", 770003)),
            "comment": f"preflight {side}"[:27],
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": filling,
        }
        check = mt5.order_check(request)
        if check is None:
            bad(f"{side}: order_check вернул None ({mt5.last_error()})")
            continue
        ok = check.retcode in (0, mt5.TRADE_RETCODE_DONE)
        print(
            f"      order_check: {'OK' if ok else 'ОТКАЗ'} "
            f"retcode={check.retcode} {getattr(check, 'comment', '')}"
        )
        if not ok:
            bad(f"{side}: order_check отклонил заявку ({check.retcode}).")

    free = float(account.margin_free or 0.0)
    margin_use = float(sc.get("max_margin_use", 0.80))
    if margins:
        one = max(margins)
        print(
            f"\n  маржа: одна заявка ~{one:.2f}, две ~{sum(margins):.2f}, "
            f"свободно {free:.2f}, лимит {margin_use:.0%} свободных"
        )
        if one > free * margin_use:
            bad(
                f"одна заявка требует {one:.2f} > {free * margin_use:.2f} "
                f"({margin_use:.0%} свободных) — бот пропустит вход."
            )
        if sum(margins) > free:
            warn(
                "две заявки вместе больше свободной маржи. Обычно вторая "
                "снимается, но при гэпе обе могут открыться."
            )
        if free > 0 and sum(margins) / free > 0.70:
            warn(
                f"две позиции займут {sum(margins) / free:.0%} свободной "
                "маржи — на 100 $ это очень тесно."
            )

    print("\n  Итог:")
    if critical:
        print(f"  НЕ ГОТОВО: критических проблем {critical}, предупреждений {warnings}.")
        code = 1
    elif warnings:
        print(f"  МОЖНО ПРОБОВАТЬ, но есть предупреждения: {warnings}.")
        code = 0
    else:
        print("  Проверки пройдены. Это не гарантия прибыли, только техника.")
        code = 0

    shutdown()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
