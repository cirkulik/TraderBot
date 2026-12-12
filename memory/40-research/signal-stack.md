---
tags: [research, setups, portfolio]
status: active
source: [docs/stack_20261210.md, docs/stack_2026-12-07.md, reports/stack_solo_20261210.csv, reports/stack_portfolio_20261210.csv]
updated: 2026-12-12
---

# Signal Stack (14 / 7 дней)

## Рабочий портфель на 2026-12-10

5 сетапов: `dip_london`, `dip_late`, `sell_break`, `fade_late`, `evening_break`.

После выключения `pullback_cross`:

| Окно | n | Сделок/день | Win% | avg R | sum R | PF | DD |
|---|---:|---:|---:|---:|---:|---:|---:|
| 14 д | 15 | 1.36 | 73.3 | +0.43 | +6.49 | 2.57 | 1.1 |
| 7 д | 9 | 1.50 | — | +0.30 | +2.71 | 1.87 | — |

До выключения (6 сетапов): 14 д +0.20 / PF 1.53; 7 д +0.25 / PF 1.68.

## Solo, 14 дней (фрагмент)

| Setup | n | avg R | PF | Win% |
|---|---:|---:|---:|---:|
| `dip_london` | 10 | +0.56 | 3.73 | 80.0 |
| `dip_late` | 7 | +0.39 | 2.33 | 71.4 |
| `sell_break` | 1 | +0.97 | — | 100 |
| `fade_late` | 3 | +0.97 | — | 100 |
| `pullback_cross` | 16 | −0.07 | 0.86 | 50.0 |
| `zone_bounce_buy` | 8 | −0.20 | 0.75 | 12.5 |
| `keltner` | 10 | −0.23 | 0.63 | 40.0 |
| `sell_noon` | 9 | −0.36 | 0.44 | 33.3 |

## Solo, 7 дней (фрагмент)

| Setup | n | avg R | PF | Win% |
|---|---:|---:|---:|---:|
| `dip_late` | 5 | +0.57 | 3.73 | 80.0 |
| `dip_london` | 6 | +0.30 | 1.87 | 66.7 |
| `sell_noon` | 5 | +0.09 | 1.22 | 60.0 |
| `pullback_cross` | 7 | −0.18 | 0.70 | 42.9 |
| `keltner` | 5 | −0.23 | 0.63 | 40.0 |

## Выводы

- Ядро: `sell_break`, `fade_late`, `dip_london`, `dip_late`.
- `pullback_cross` отрицателен и соло, и в портфеле — выключен.
- `evening_break` за 14 дней не торговал.
- Остальные сетапы на 14 днях в минусе — не включать.
- Частотность после снятия `pullback_cross` падает с ~2.45 до ~1.36 сделки/день.

> [!warning] Режим рынка
> Ноябрь–декабрь 2026 gold падал, поэтому лонги `dip_london`/`dip_late` могли
> выигрывать от режима, а не от устойчивого edge. 7 дней = 6 торговых дней.

## Связанные заметки

[[signal-setups]] · [[methodology]] · [[2026-12-10-remove-pullback-cross]] · [[micro-results]]
