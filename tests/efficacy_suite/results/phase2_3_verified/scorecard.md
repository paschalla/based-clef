# Based Clef Efficacy Scorecard

- **Generated:** `2026-11-15T18:25:18Z`
- **Config:** `mode=both`, `repeat=1`, `hud=on`
- **Overall Pass Gate:** **PASS**
- **Totals:** `16` runs, `70` Clef calls, `11` LLM calls, `178.41s` cumulative wall time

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
| `S0` | 1/1 (100%) | 0 | 0 | 0 | 0 | 189.0/487.2 | 3.0 | 9.72 | 6.05 |
| `S1` | 1/1 (100%) | 0 | 0 | 0 | 0 | 425.5/1346.2 | 2.0 | 3.4 | 2.93 |
| `S2` | 1/1 (100%) | 0 | 0 | 0 | 0 | 373.5/1549.2 | 4.0 | 5.31 | 4.85 |
| `S3` | 1/1 (100%) | 0 | 0 | 0 | 0 | 613.5/1287.8 | 4.0 | 5.79 | 5.3 |
| `S4` | 1/1 (100%) | 0 | 0 | 0 | 0 | 615.0/6195.8 | 4.0 | 12.13 | 11.69 |
| `S5` | 1/1 (100%) | 0 | 0 | 0 | 0 | 373.0/6057.9 | 5.0 | 12.39 | 11.97 |
| `S6` | 1/1 (100%) | 0 | 0 | 0 | 0 | 503.5/1192.0 | 2.0 | 6.77 | 6.77 |
| `S7` | 1/1 (100%) | 0 | 0 | 0 | 0 | 451.5/1243.7 | 2.0 | 3.64 | 2.47 |

## Mode: `live`

| Scenario | Pass | Premature Close | False Done | Dup Actions | NoEffect Misattrib | Ready p50/p95 (ms) | Avg Steps | Avg Wall (s) | Avg Lived (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `S0` | 1/1 (100%) | 0 | 0 | 0 | 0 | 191.0/490.0 | 3.0 | 15.45 | 6.05 |
| `S1` | 1/1 (100%) | 0 | 0 | 0 | 0 | 424.5/1347.6 | 2.0 | 8.16 | 7.72 |
| `S2` | 1/1 (100%) | 0 | 0 | 0 | 0 | 377.0/1553.8 | 4.0 | 14.36 | 13.89 |
| `S3` | 1/1 (100%) | 0 | 0 | 0 | 0 | 614.5/1318.0 | 4.0 | 14.28 | 13.82 |
| `S4` | 1/1 (100%) | 0 | 0 | 0 | 0 | 600.0/6219.8 | 4.0 | 24.54 | 23.83 |
| `S5` | 1/1 (100%) | 0 | 0 | 0 | 0 | 375.0/6070.4 | 5.0 | 19.91 | 19.41 |
| `S6` | 1/1 (100%) | 0 | 0 | 0 | 0 | 504.0/1155.6 | 2.0 | 15.46 | 15.46 |
| `S7` | 1/1 (100%) | 0 | 0 | 0 | 0 | 454.5/1246.0 | 2.0 | 7.11 | 5.46 |

## Pre-Fix Baseline (§1 Repro)
- **R1 (Server Down):** `Unstructured ERR_CONNECTION_REFUSED; browser closed in 0.6s`
- **R2 (Offline Stuck):** `Auto-denied non-TTY stuck prompt and closed at 7.8s`
- **R3 (Live Fast):** `Closed immediately (0s linger) on completion`
- **R4/R5 (Live Slow):** `2/2 runs misattributed slow async Generate click as no-effect`
