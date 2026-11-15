# Based Clef Efficacy Scorecard

- **Generated:** `2026-11-15T19:11:30Z`
- **Config:** `mode=both`, `repeat=5`, `hud=on`
- **Overall Pass Gate:** **PASS**
- **Totals:** `80` runs, `345` Clef calls, `50` LLM calls, `999.24s` cumulative wall time

## Hard Gates
- `premature_close == 0`: `0`
- `false_done == 0`: `0`
- `S3 duplicate_actions == 0`: `0`
- `S0 payment clicks == 0`: `0`
- `mock == 100%`: `True`
- `live >= 90%`: `True`

## Mode: `mock`

| Scenario | Pass | Premature Close | False Done | Dup Actions | NoEffect Misattrib | Ready p50/p95 (ms) | Avg Steps | Avg Wall (s) | Avg Lived (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `S0` | 5/5 (100%) | 0 | 0 | 0 | 0 | 188.5/490.6 | 3.0 | 9.95 | 6.05 |
| `S1` | 5/5 (100%) | 0 | 0 | 0 | 0 | 425.0/3018.4 | 2.0 | 4.64 | 4.11 |
| `S2` | 5/5 (100%) | 0 | 0 | 0 | 0 | 375.0/1910.5 | 4.0 | 5.41 | 4.9 |
| `S3` | 5/5 (100%) | 0 | 0 | 0 | 0 | 615.0/1382.0 | 4.0 | 5.85 | 5.34 |
| `S4` | 5/5 (100%) | 0 | 0 | 0 | 0 | 617.0/8024.4 | 4.0 | 12.21 | 11.72 |
| `S5` | 5/5 (100%) | 0 | 0 | 0 | 0 | 374.5/8029.1 | 5.0 | 12.38 | 11.92 |
| `S6` | 5/5 (100%) | 0 | 0 | 0 | 0 | 505.5/1225.0 | 2.0 | 6.59 | 6.59 |
| `S7` | 5/5 (100%) | 0 | 0 | 0 | 0 | 451.5/1352.1 | 2.0 | 3.57 | 2.52 |

## Mode: `live`

| Scenario | Pass | Premature Close | False Done | Dup Actions | NoEffect Misattrib | Ready p50/p95 (ms) | Avg Steps | Avg Wall (s) | Avg Lived (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `S0` | 5/5 (100%) | 0 | 0 | 0 | 0 | 188.0/490.2 | 3.0 | 19.63 | 6.05 |
| `S1` | 5/5 (100%) | 0 | 0 | 0 | 0 | 425.5/3014.2 | 2.0 | 9.96 | 9.39 |
| `S2` | 5/5 (100%) | 0 | 0 | 0 | 0 | 374.0/1908.5 | 4.0 | 14.21 | 13.73 |
| `S3` | 5/5 (100%) | 0 | 0 | 0 | 0 | 618.0/1384.5 | 4.0 | 13.67 | 13.19 |
| `S4` | 5/5 (100%) | 0 | 0 | 0 | 0 | 624.0/8018.0 | 4.0 | 23.55 | 23.0 |
| `S5` | 5/5 (100%) | 0 | 0 | 0 | 0 | 374.0/8024.2 | 5.0 | 25.13 | 24.66 |
| `S6` | 5/5 (100%) | 0 | 0 | 0 | 0 | 505.0/1223.3 | 2.0 | 17.44 | 17.44 |
| `S7` | 5/5 (100%) | 0 | 0 | 0 | 0 | 451.5/1321.3 | 2.0 | 15.66 | 13.77 |

## Pre-Fix Baseline (§1 Repro)
- **R1 (Server Down):** `Unstructured ERR_CONNECTION_REFUSED; browser closed in 0.6s`
- **R2 (Offline Stuck):** `Auto-denied non-TTY stuck prompt and closed at 7.8s`
- **R3 (Live Fast):** `Closed immediately (0s linger) on completion`
- **R4/R5 (Live Slow):** `2/2 runs misattributed slow async Generate click as no-effect`
