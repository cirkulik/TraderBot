---
tags: [moc, index]
status: active
source: [README.md, TRADING_BOTS_FULL.md, docs/, run_*.py, goldbot/]
updated: 2026-12-12
---

# GoldBot Memory — Index

Карта знаний проекта GoldBot (XAUUSD, MT5). Это **дайджест**, а не замена коду и `docs/`.
Источник истины — код, `config.example.json` и `docs/`. Если заметка расходится с кодом,
прав код; заметку нужно обновить.

> [!info] Как пользоваться
> 1. Открой эту карту.
> 2. Перейди в заметку по теме (стратегия, эксперимент, API, риск).
> 3. Только потом читай код и запускай команды.
> 4. После работы обнови затронутую заметку и, если появился новый факт/баг/решение,
>    добавь его в `80-issues/` или `90-decisions/`.

## Карта

### 10 — Architecture
- [[overview]] — из каких процессов и модулей состоит система.
- [[processes]] — какой `run_*.py` что делает и как запускается.
- [[data-flow]] — путь от терминала MT5 до журнала и отчёта.

### 20 — Strategies
- [[signal-setups]] — 14 M5-сетапов: направление, сессия, триггер, статус.
- [[micro-variants]] — micro v1…v7b: входы, выходы, magic, счета, статус.
- [[entries-exits]] — adaptive/limit/breakout/random и логика выходов.
- [[filters]] — спред, новости, часы, тренд, режим волатильности.

### 30 — Markets & API
- [[amarkets]] — рабочий брокер, символ, спред, счета.
- [[mt5-server-time]] — серверное время UTC+2 и все связанные грабли.
- [[spread-slippage]] — издержки, которые съедают micro-edge.

### 40 — Research
- [[methodology]] — как считаются бэктесты и что считается доказательством.
- [[signal-stack]] — результаты сетапов и портфеля на 14/7 днях.
- [[micro-results]] — фактические результаты micro на VPS.
- [[forward-analysis]] — forward от филла, MFE/MAE, `analyze_forward.py`.

### 50 — Experiments
- [[rules]] — pre-registration, критерии, запрет optional stopping.
- [[pilot-20261207]] — v3/v5b, старые выходы.
- [[fixed-20261210]] — v6/v6b, фиксированные выходы.
- [[hours-20261211]] — v7/v7b, фильтр торговых часов.

### 60 — Risk
- [[risk-policy]] — лот, SL, дневные предохранители, demo-only.
- [[constraints]] — жёсткие запреты проекта.

### 70 — Operations
- [[runbooks]] — команды запуска/остановки и проверки.
- [[weekend-mode]] — как отключены торговля и Telegram в выходные.
- [[tick-recorder]] — запись тиков, файлы, диагностика.

### 80 — Issues
- [[known-bugs]] — известные баги и статус фиксов.

### 90 — Decisions
- [[2026-12-10-remove-pullback-cross]]
- [[2026-12-10-fixed-exits]]
- [[2026-12-11-v7-hours]]

### Справочники
- [[glossary]] — R, PF, DD, MFE/MAE, спред, slippage, experiment_id.
- [[open-questions]] — всё, что помечено «проверить».

## Конвенции

- **Frontmatter**: `tags`, `status` (`active` / `deprecated` / `unverified`), `source`, `updated`.
- **Только подтверждённое**: утверждение либо ссылается на файл/док/коммит, либо
  помечено callout-ом `> [!warning] проверить`.
- **Связи**: wikilinks в двойных квадратных скобках; точка входа — эта заметка.
- **Без секретов**: не копируем `config.json`, `data/account.json`, токены и пароли.
- **Язык**: заголовки и термины — английские, пояснения — русские; имена кода как есть.
- **Окна анализа**: только 14 и 7 дней (30 — верхняя граница). 90 дней не используем.

## Состояние на 2026-12-12

- `origin/main` = `4b23ddd` (v7/v7b добавлены, не запущены).
- Рабочий портфель: 5 сетапов, `pullback_cross` выключен.
- micro: v3/v5b — `pilot-20261207`; v6/v6b — `fixed-20261210`; v7/v7b — `hours-20261211`.
- `micro.allow_live = false`; торговля только на демо.
