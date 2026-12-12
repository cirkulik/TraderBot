---
tags: [operations, runbook]
status: active
source: [run_micro.py, run_tick_recorder.py, analyze_forward.py, research/stack_windows.py, docs/v7_hours_20261211.md]
updated: 2026-12-12
---

# Runbooks

## Micro: dry-run / проверка

```powershell
py -3.13 run_micro.py --once --dry-run
py -3.13 preflight_micro.py
```

В примере micro уже `enabled: true`, `dry_run: false` — `--force` для запуска
не нужен. `--dry-run` остаётся ручным переключателем для проверки.

`preflight_micro.py` проверяет счёт, символ, лот, SL/TP, минимальные стопы,
маржу и `order_check` — без реальных сделок.

## Micro: рабочий запуск

```powershell
# v3 / v5b: сохранить старый pilot id
py -3.13 run_micro.py --loop --no-telegram --variant v3  --experiment-id pilot-20261207 --terminal "C:\...\terminal64.exe" --no-saved-account
py -3.13 run_micro.py --loop --no-telegram --variant v5b --experiment-id pilot-20261207 --terminal "C:\...\terminal64.exe" --no-saved-account

# v6 / v6b: id уже в пресете, флаг НЕ передавать
py -3.13 run_micro.py --loop --no-telegram --variant v6  --terminal "C:\...\terminal64.exe" --no-saved-account
py -3.13 run_micro.py --loop --no-telegram --variant v6b --terminal "C:\...\terminal64.exe" --no-saved-account

# v7 / v7b: id уже в пресете, флаг НЕ передавать
py -3.13 run_micro.py --loop --no-telegram --variant v7  --terminal "C:\...\terminal64.exe" --no-saved-account
py -3.13 run_micro.py --loop --no-telegram --variant v7b --terminal "C:\...\terminal64.exe" --no-saved-account
```

> [!danger] `--experiment-id`
> Для v6/v6b/v7/v7b не передавать: пресет уже ставит `fixed-20261210` /
> `hours-20261211`. Флаг перебьёт id и испортит журнал.

`--no-saved-account` — взять счёт, в который залогинен терминал; на VPS это
основной режим.

## Остановка

```powershell
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match 'run_micro.*--variant\s+v7' } |
  Select-Object ProcessId, CommandLine
# затем
Stop-Process -Id <pid>
```

Не убивать чужие процессы `run_live`/`run_scalper` по маске `run_`.

## Проверка логов

```powershell
Select-String data\micro_v7.log  -Pattern 'эксперимент:|торговые часы|SL 100' | Select-Object -Last 4
Select-String data\micro_v7b.log -Pattern 'эксперимент:|\[RANDOM\]'      | Select-Object -Last 4
```

Ожидаемо: `эксперимент: hours-20261211 | вариант v7`, строка часов
`01, 05, 07, 09, 11, 22`, `SL 100`, `TP нет`. У v7b — `[RANDOM] ... 8.0 вход/ч seed 211`.

## Анализ

```powershell
py -3.13 analyze_forward.py --variant v6 v6b --experiment-id fixed-20261210
py -3.13 analyze_forward.py --experiment-id hours-20261211
py -3.13 research/stack_windows.py --windows 14 7 --tag 20261210
py -3.13 research/stack_variants.py
```

## Обновление кода на VPS

1. Остановить затрагиваемые процессы (только свои).
2. `git pull` в каталоге бота.
3. Проверить, что v3/v5b не изменили торговую логику; если изменили — не
   перезапускать их, иначе сломается pilot-сравнение.
4. Запустить нужные варианты, проверить лог-строку старта.
5. Убедиться, что `experiment_id` не перебит.

> [!warning] Доступ
> Прямого доступа к VPS нет: запуск/остановку выполняет пользователь. Агент
> готовит команды и проверяет присланные логи/журналы.

## Выходные

В субботу/воскресенье (по `Europe/Moscow`) торговля и Telegram-рассылки
отключены: `run_hourly --loop` не считает отчёты, `run_news` не отправляет
дайджест, `TelegramBot` блокирует send/broadcast. Ручные `--print` и
`--no-telegram` работают. Подробнее: [[weekend-mode]].

## Tick recorder

```powershell
py -3.13 run_tick_recorder.py --once --dry-run
py -3.13 run_tick_recorder.py --loop --terminal "C:\...\terminal64.exe" --no-saved-account
```

Только **один** экземпляр. См. [[tick-recorder]].

## Связанные заметки

[[processes]] · [[micro-variants]] · [[hours-20261211]] · [[tick-recorder]] · [[known-bugs]]
