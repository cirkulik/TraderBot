---
tags: [operations, data, ticks]
status: active
source: [run_tick_recorder.py, docs/vps_20261209_10_days34.md]
updated: 2026-12-12
---

# Tick Recorder

`run_tick_recorder.py` пишет тики XAUUSD в сжатые CSV для forward-анализа.

## Файлы

- `data/ticks/XAUUSDb_YYYYMMDD.csv.gz` — тики за UTC-день.
- `data/ticks/meta_YYYYMMDD.json` — метаданные, включая `server_offset_hours`.
- `data/ticks/gaps.log` — дыры больше `--max-gap`.

## Время

- MT5 отдаёт `tick.time` в **серверном** времени.
- В файл пишутся `time_server` и `time_utc` (пересчёт по смещению).
- Тики группируются по **UTC**, не по серверным суткам.
- Смещение принимается только по свежему тику (отклонение от целого часа ≤ 1 мин),
  иначе можно поймать `UTC+1` в дневной перерыв.

## Запуск

```powershell
py -3.13 run_tick_recorder.py --once --dry-run
py -3.13 run_tick_recorder.py --loop --terminal "C:\...\terminal64.exe" --no-saved-account
```

**Один экземпляр.** Дубли не нужны: дедуп по `time_msc` есть, но нагрузка лишняя.

## Известные баги (исправлены)

1. `np.void` не имеет `.time`; читать только `tick["time"]`.
2. `tick.flags` — флаг памяти numpy, не поле тика.
3. Окно `copy_ticks_range` не сдвигалось на `offset` — искало на 2 ч в прошлом.

Симптом до фикса: «0 тиков», хотя терминал подключён. После фикса на 09–10.12
записано 52 924 и 54 576 тиков, дублей нет. См. [[known-bugs]].

## Связанные заметки

[[mt5-server-time]] · [[forward-analysis]] · [[runbooks]] · [[known-bugs]]
