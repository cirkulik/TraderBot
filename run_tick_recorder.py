"""Тик-рекордер XAUUSD для живого эксперимента (ТЗ 2026-12-06).

Пишет все тики через `mt5.copy_ticks_range` в `data/ticks/XAUUSDb_YYYYMMDD.csv.gz`
(один файл на сутки UTC). Рядом — `meta_YYYYMMDD.json` со смещением сервера.
Дыры больше `--max-gap` секунд в торговые часы пишутся в `data/ticks/gaps.log`.

Важно про время: MT5 отдаёт `tick.time` в серверном времени (эпоха, сдвинутая
на смещение брокера). В файл пишутся и `time_server` (как есть), и `time_utc`
(пересчёт по смещению). Сутки группируются по UTC, а не по серверу.

Ключевые детали, без которых рекордер молча пишет ноль тиков:
  * `copy_ticks_range` ждёт окно в серверном времени, поэтому к `now` надо
    прибавлять `offset` часов;
  * поля numpy-записи читаются только по имени (`tick["time"]`): у `np.void`
    нет атрибута `.time`, а `.flags` — это флаги памяти numpy, а не поле тика.

Запуск:
    py -3.13 run_tick_recorder.py --once --dry-run
    py -3.13 run_tick_recorder.py --loop --terminal "D:\\MT5\\v2\\terminal64.exe" --no-saved-account
    start_tick_recorder.bat

Ордера не отправляются: только чтение тиков.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

import MetaTrader5 as mt5

from goldbot.config import ROOT, load_config
from goldbot.data import connect, ensure_symbol, shutdown

COLUMNS = [
    "time_msc",
    "time_server",
    "time_utc",
    "bid",
    "ask",
    "last",
    "volume",
    "flags",
]


def _log(path: Path, message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def _utc_day(server_epoch: float, offset_hours: int) -> str:
    moment = datetime.fromtimestamp(
        float(server_epoch) - offset_hours * 3600, tz=timezone.utc
    )
    return moment.strftime("%Y%m%d")


def _server_text(server_epoch: float) -> str:
    # Серверная эпоха печатается как есть — это и есть время сервера.
    return datetime.fromtimestamp(float(server_epoch), tz=timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def _utc_text(server_epoch: float, offset_hours: int) -> str:
    moment = datetime.fromtimestamp(
        float(server_epoch) - offset_hours * 3600, tz=timezone.utc
    )
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def _f(tick, name, default=0):
    """Поле тика по имени (без конфликтов с атрибутами numpy, напр. .flags)."""
    try:
        return tick[name]
    except (KeyError, IndexError, ValueError, TypeError):
        return getattr(tick, name, default)


def _last_msc(path: Path) -> int:
    """Последний time_msc в файле (для дедупликации после перезапуска)."""
    if not path.exists() or path.stat().st_size == 0:
        return 0
    last = 0
    try:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                try:
                    last = max(last, int(row.get("time_msc") or 0))
                except (TypeError, ValueError):
                    continue
    except OSError:
        return 0
    return last


class TickRecorder:
    def __init__(self, args) -> None:
        self.args = args
        self.symbol = args.symbol
        self.dry_run = bool(getattr(args, "dry_run", False))
        self.out_dir = ROOT / args.out
        if not self.dry_run:
            self.out_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.out_dir / "recorder.log"
        self.gaps_path = self.out_dir / "gaps.log"
        self.skip_hours = {int(hour) for hour in (args.skip_hours or [23, 0])}
        self.offset = 0
        self._offset_checked = 0.0
        self._last_by_day: dict[str, int] = {}
        self._meta_written: set[str] = set()
        self._last_time = 0.0
        self._rows = 0
        self._empty_polls = 0
        self._last_empty_log = 0.0

    def _status(self) -> str:
        """Короткий статус терминала для лога: подключён ли и под каким счётом."""
        terminal = mt5.terminal_info()
        account = mt5.account_info()
        connected = bool(getattr(terminal, "connected", False))
        login = getattr(account, "login", None) if account else None
        server = getattr(account, "server", "") if account else ""
        return (
            f"connected={connected} account={login or '—'} server={server or '—'}"
        )

    def _refresh_offset(self) -> None:
        now = time.time()
        if now - self._offset_checked < 60:
            return
        self._offset_checked = now
        # Смещение берём прямо из эпохи свежего тика: tick.time - реальный UTC.
        # Если эпоха уже в UTC (как у этого брокера), получится 0.
        tick = mt5.symbol_info_tick(self.symbol)
        if tick is None or not float(tick.time):
            return
        diff = float(tick.time) - now
        offset = int(round(diff / 3600.0))
        # Доверяем, только если тик свежий: у свежего тика diff почти точно
        # равен offset*3600 (в пределах минуты). В выходные/на перерыве тик
        # старый, и оценка врёт (например, 69 минут дают ложный UTC+1).
        if abs(diff - offset * 3600.0) > 60 or not (-12 <= offset <= 14):
            return
        if offset != self.offset:
            self.offset = offset
            _log(self.log_path, f"смещение сервера: UTC{offset:+d}")

    def _trading_hours(self, server_epoch: float) -> bool:
        server = datetime.fromtimestamp(float(server_epoch), tz=timezone.utc)
        if server.weekday() >= 5:
            return False
        return server.hour not in self.skip_hours

    def _paths(self, day: str) -> tuple[Path, Path]:
        return (
            self.out_dir / f"{self.symbol}_{day}.csv.gz",
            self.out_dir / f"meta_{day}.json",
        )

    def _write_meta(self, meta_path: Path, day: str) -> None:
        if day in self._meta_written:
            return
        meta = {
            "symbol": self.symbol,
            "date_utc": day,
            "server_offset_hours": self.offset,
            "columns": COLUMNS,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "note": "time_server — время сервера MT5, time_utc — пересчёт по offset",
        }
        try:
            meta_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError:
            pass
        self._meta_written.add(day)

    def _check_gap(self, ticks) -> None:
        if ticks is None or len(ticks) == 0:
            return
        new = [
            tick
            for tick in ticks
            if float(_f(tick, "time") or 0) > self._last_time
        ]
        if new and self._last_time > 0:
            first = float(_f(new[0], "time") or 0)
            gap = first - self._last_time
            if gap > self.args.max_gap and self._trading_hours(first):
                line = (
                    f"{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} "
                    f"{self.symbol} gap={gap:.1f}s "
                    f"from={_server_text(self._last_time)} "
                    f"to={_server_text(first)} offset=UTC{self.offset:+d}"
                )
                if self.dry_run:
                    print(line, flush=True)
                else:
                    _log(self.gaps_path, line)
        last = max(float(_f(tick, "time") or 0) for tick in ticks)
        self._last_time = max(self._last_time, last)

    def _write(self, ticks) -> int:
        if ticks is None or len(ticks) == 0:
            return 0
        by_day: dict[str, list] = defaultdict(list)
        for tick in ticks:
            epoch = float(_f(tick, "time") or 0)
            if epoch <= 0:
                continue
            by_day[_utc_day(epoch, self.offset)].append(tick)

        written = 0
        for day, group in by_day.items():
            data_path, meta_path = self._paths(day)
            if day not in self._last_by_day:
                self._last_by_day[day] = 0 if self.dry_run else _last_msc(data_path)
            if not self.dry_run:
                self._write_meta(meta_path, day)
            last = self._last_by_day[day]
            rows = []
            for tick in group:
                msc = int(_f(tick, "time_msc") or 0)
                if msc <= last:
                    continue
                last = msc
                epoch = float(_f(tick, "time") or msc / 1000.0)
                rows.append(
                    {
                        "time_msc": msc,
                        "time_server": _server_text(epoch),
                        "time_utc": _utc_text(epoch, self.offset),
                        "bid": f"{float(_f(tick, 'bid')):.2f}",
                        "ask": f"{float(_f(tick, 'ask')):.2f}",
                        "last": f"{float(_f(tick, 'last') or 0.0):.2f}",
                        "volume": int(_f(tick, "volume") or 0),
                        "flags": int(_f(tick, "flags") or 0),
                    }
                )
            self._last_by_day[day] = last
            if not rows:
                continue
            if not self.dry_run:
                new_file = not data_path.exists() or data_path.stat().st_size == 0
                with gzip.open(data_path, "at", encoding="utf-8", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=COLUMNS)
                    if new_file:
                        writer.writeheader()
                    writer.writerows(rows)
            written += len(rows)
            self._rows += len(rows)
        return written

    def poll(self) -> int:
        self._refresh_offset()
        now = time.time()
        # Всегда берём с запасом: дедупликация по time_msc уберёт повторы.
        start = now - max(30.0, self.args.history_minutes * 60)
        shift = self.offset * 3600
        start_dt = datetime.fromtimestamp(start + shift, tz=timezone.utc)
        end_dt = datetime.fromtimestamp(now + 2 + shift, tz=timezone.utc)
        ticks = mt5.copy_ticks_range(
            self.symbol, start_dt, end_dt, mt5.COPY_TICKS_ALL
        )
        if ticks is None:
            _log(self.log_path, f"copy_ticks_range: {mt5.last_error()}")
            return 0
        if len(ticks) == 0:
            self._empty_polls += 1
            now_ts = time.time()
            if self._empty_polls == 1 or now_ts - self._last_empty_log >= 300:
                self._last_empty_log = now_ts
                _log(
                    self.log_path,
                    f"тиков нет ({self._empty_polls} опросов подряд) · {self._status()}",
                )
            return 0
        self._empty_polls = 0
        self._check_gap(ticks)
        return self._write(ticks)

    def run(self) -> None:
        _log(
            self.log_path,
            f"старт {self.symbol} · файл на сутки UTC · опрос {self.args.poll:.1f} с "
            f"· дыра > {self.args.max_gap:.1f} с · каталог {self.out_dir}",
        )
        _log(self.log_path, f"терминал: {self._status()}")
        try:
            while True:
                started = time.time()
                try:
                    self.poll()
                except Exception as exc:  # noqa: BLE001 - рекордер не должен падать
                    _log(self.log_path, f"ОШИБКА: {type(exc).__name__}: {exc}")
                elapsed = time.time() - started
                time.sleep(max(0.2, self.args.poll - elapsed))
        except KeyboardInterrupt:
            _log(self.log_path, "остановлен пользователем")


def cli() -> int:
    parser = argparse.ArgumentParser(
        description="GoldBot: запись тиков XAUUSD в data/ticks"
    )
    parser.add_argument("--once", action="store_true", help="один опрос и выход")
    parser.add_argument("--loop", action="store_true", help="работать постоянно")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="читать тики и считать, но ничего не писать на диск",
    )
    parser.add_argument("--symbol", default=None, help="символ (по умолчанию micro.symbol)")
    parser.add_argument("--out", default="data/ticks", help="каталог для файлов")
    parser.add_argument("--poll", type=float, default=1.0, help="опрос, секунд")
    parser.add_argument(
        "--history-minutes",
        type=float,
        default=5.0,
        help="сколько минут перечитывать на каждом опросе (дедуп по time_msc)",
    )
    parser.add_argument(
        "--max-gap",
        type=float,
        default=2.0,
        help="порог дыры в торговые часы, секунд",
    )
    parser.add_argument(
        "--skip-hours",
        type=int,
        nargs="*",
        default=None,
        help="часы сервера, когда дыры не считаются (по умолчанию 23 0)",
    )
    parser.add_argument("--config", default=None, help="путь к config.json")
    parser.add_argument("--login", default=None, help="логин MT5")
    parser.add_argument("--password", default=None, help="пароль MT5")
    parser.add_argument("--server", default=None, help="сервер MT5")
    parser.add_argument("--terminal", default=None, help="путь к terminal64.exe")
    parser.add_argument(
        "--no-saved-account",
        action="store_true",
        help="не использовать data/account.json",
    )
    args = parser.parse_args()

    if args.once and args.loop:
        parser.error("нельзя одновременно --once и --loop")
    if not args.once and not args.loop:
        parser.error("укажите --once или --loop")

    cfg = load_config(args.config)
    micro = cfg.get("micro") or {}
    if not args.symbol:
        args.symbol = str(micro.get("symbol") or cfg.get("symbol") or "XAUUSD")
    if args.skip_hours is None:
        args.skip_hours = [int(hour) for hour in (micro.get("skip_hours") or [23, 0])]

    terminal = args.terminal or (cfg.get("execution") or {}).get("terminal_path") or None
    try:
        connect(
            path=terminal,
            login=args.login,
            password=args.password,
            server=args.server,
            use_saved=not args.no_saved_account,
        )
        ensure_symbol(args.symbol)
    except Exception as exc:  # noqa: BLE001
        print(f"[ticks] MT5: {exc}")
        return 2

    recorder = TickRecorder(args)
    try:
        if args.once:
            count = recorder.poll()
            suffix = " (dry-run, на диск не писалось)" if args.dry_run else ""
            print(f"[ticks] записано {count} новых тиков{suffix}")
        else:
            recorder.run()
    finally:
        shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
