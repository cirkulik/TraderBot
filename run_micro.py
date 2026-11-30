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

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from goldbot.config import load_config
from goldbot.data import connect, forget_account
from goldbot.micro import MicroScalper


def cli() -> int:
    parser = argparse.ArgumentParser(
        description="Микро-скальпер GoldBot: импульс у середины M1, малый стоп"
    )
    parser.add_argument("--once", action="store_true", help="один проход и выход")
    parser.add_argument("--loop", action="store_true", help="работать постоянно")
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
        "--forget", action="store_true", help="забыть сохранённый счёт MT5"
    )
    args = parser.parse_args()

    if args.once and args.loop:
        parser.error("нельзя одновременно --once и --loop")
    if not args.once and not args.loop:
        parser.error("укажите --once или --loop")

    cfg = load_config(args.config)
    mc = cfg.get("micro") or {}
    dry_run = bool(args.dry_run or mc.get("dry_run", True))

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

    if args.once:
        bot.startup()
        bot.tick(force_status=True)
        return 0

    bot.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
