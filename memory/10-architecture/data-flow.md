---
tags: [architecture, data]
status: active
source: [goldbot/data.py, goldbot/micro.py, run_tick_recorder.py, analyze_forward.py, docs/vps_20261209_10_days34.md]
updated: 2026-12-12
---

# Data Flow

```text
MT5 terminal (счёт)
   │  MetaTrader5 Python API
   ▼
goldbot/data.py  ── тики, M1/M5, символы, счёт
   │
   ├─► run_live.py / strategy.py ──► signals.csv ──► run_executor.py ──► сделки
   ├─► run_micro.py / micro.py ────► micro_<variant>.csv + micro_<variant>.log
   ├─► run_scalper.py ─────────────► scalper.csv
   ├─► run_tick_recorder.py ───────► data/ticks/XAUUSDb_YYYYMMDD.csv.gz
   └─► run_monitor.py ─────────────► monitor_last.json, статистика 7/14
```

## Журналы

- `data/micro_<variant>.csv` — сделки micro: `open`/`close`, `profit` (net, включая
  commission/swap), `result_r`, `mfe`/`mae`, `experiment_id`, `variant`.
- `data/micro_<variant>.log` — человекочитаемый лог: старт, параметры, пропуски,
  причины закрытия.
- `data/shadow_<variant>.csv` — почему вход не взят (cooldown, spread, news, trend…).
- `data/signals.csv` — сигналы live и их исходы.
- `data/ticks/*.csv.gz` — сырые тики; `meta_YYYYMMDD.json` — смещение сервера.

## Время в данных

- `tick.time` от MT5 — **серверное** время (UTC+2 у AMarkets).
- В `data/ticks/*.csv.gz` пишутся и `time_server`, и `time_utc`.
- Журналы micro содержат `ts_utc` (UTC) и серверные поля; дневная сверка может
  расходиться на вечер предыдущего UTC-дня. Подробнее: [[mt5-server-time]].
- M5 CSV в исследовательских прогонах — в серверном времени, но при обновлении
  из MT5 нужно проверять, что не добавился сдвиг.

## Путь от сигнала до отчёта

1. Процесс читает тик/бар.
2. `_gate`/`strategy` решает, есть ли вход.
3. Сделка пишется в CSV на `open` и `close`.
4. `analyze_forward.py` считает forward-return, MFE/MAE, bootstrap по тикам.
5. `research/stack_windows.py` пересчитывает сетапы на 14/7 днях.

## Связанные заметки

[[overview]] · [[processes]] · [[micro-results]] · [[forward-analysis]] · [[methodology]]
