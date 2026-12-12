---
tags: [research, forward, tooling]
status: active
source: [analyze_forward.py, docs/vps_20261209_10_days34.md]
updated: 2026-12-12
---

# Forward Analysis

`analyze_forward.py` — аудит и forward-return по журналам и тикам.

## Что читает

- Тики: `data/ticks/XAUUSD_YYYYMMDD.csv.gz` / `XAUUSDb_*`.
- Shadow-лог: `data/shadow_<variant>.csv`.
- Журнал: `data/micro_<variant>.csv`.

## Что считает

- Forward-return на горизонтах 5…300 с **от цены входа (fill)**.
- MFE/MAE по тикам.
- Bootstrap-ДИ и permutation-тест.
- Фильтры по shadow-логу (опция `--filters`): часы, ATR M1(14), всплески
  волатильности; фиксируются 8 вариантов и тестируются на тех же сделках.

## Команды

```powershell
py -3.13 analyze_forward.py --experiment-id 20261208
py -3.13 analyze_forward.py --variant v2 --control v5a --experiment-id test
py -3.13 analyze_forward.py --experiment-id 20261208 --filters
py -3.13 analyze_forward.py --audit --experiment-id pilot-20261207
py -3.13 analyze_forward.py --variant v6 v6b --experiment-id fixed-20261210
```

## Важно

- Forward **от сигнала** завышен: у лимитных входов часть движения уходит на
  подход к лимиту. Для оценки edge использовать **fill**.
- `--audit` проверяет журналы на дубли/битые gzip и сходимость `open`/`close`.
- Отчёты пишутся в `docs/forward_<experiment_id>.md` и `.csv`.

## Связанные заметки

[[micro-results]] · [[methodology]] · [[tick-recorder]] · [[known-bugs]]
