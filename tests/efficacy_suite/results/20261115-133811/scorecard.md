# Based Clef Efficacy Scorecard

- **Generated:** `2026-11-15T18:54:22Z`
- **Config:** `mode=both`, `repeat=5`, `hud=on`
- **Overall Pass Gate:** **PASS**
- **Totals:** `80` runs, `351` Clef calls, `56` LLM calls, `967.69s` cumulative wall time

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
| `S0` | 5/5 (100%) | 0 | 0 | 0 | 0 | 188.5/489.6 | 3.0 | 9.92 | 6.05 |
| `S1` | 5/5 (100%) | 0 | 0 | 0 | 0 | 426.0/2983.2 | 2.0 | 4.66 | 4.14 |
| `S2` | 5/5 (100%) | 0 | 0 | 0 | 0 | 375.0/1907.2 | 4.0 | 5.54 | 4.96 |
| `S3` | 5/5 (100%) | 0 | 0 | 0 | 0 | 618.0/1383.5 | 4.0 | 5.85 | 5.34 |
| `S4` | 5/5 (100%) | 0 | 0 | 0 | 0 | 622.5/8027.1 | 4.0 | 12.26 | 11.72 |
| `S5` | 5/5 (100%) | 0 | 0 | 0 | 0 | 374.0/8031.1 | 5.0 | 12.42 | 11.94 |
| `S6` | 5/5 (100%) | 0 | 0 | 0 | 0 | 504.0/1224.0 | 2.0 | 6.48 | 6.48 |
| `S7` | 5/5 (100%) | 0 | 0 | 0 | 0 | 451.0/1350.2 | 2.0 | 3.62 | 2.5 |

## Mode: `live`

| Scenario | Pass | Premature Close | False Done | Dup Actions | NoEffect Misattrib | Ready p50/p95 (ms) | Avg Steps | Avg Wall (s) | Avg Lived (s) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `S0` | 5/5 (100%) | 0 | 0 | 0 | 0 | 196.5/486.0 | 3.0 | 14.91 | 6.05 |
| `S1` | 5/5 (100%) | 0 | 0 | 0 | 0 | 427.0/3019.3 | 2.0 | 8.86 | 8.4 |
| `S2` | 5/5 (100%) | 0 | 0 | 0 | 0 | 373.0/1911.2 | 4.0 | 13.07 | 12.6 |
| `S3` | 5/5 (100%) | 0 | 0 | 0 | 0 | 614.5/1382.5 | 4.0 | 15.63 | 15.15 |
| `S4` | 5/5 (100%) | 0 | 0 | 0 | 0 | 494.5/8021.1 | 4.4 | 29.19 | 28.62 |
| `S5` | 5/5 (100%) | 0 | 0 | 0 | 0 | 374.0/8023.2 | 5.0 | 25.3 | 24.79 |
| `S6` | 5/5 (100%) | 0 | 0 | 0 | 0 | 500.5/1225.0 | 2.0 | 16.77 | 16.77 |
| `S7` | 5/5 (100%) | 0 | 0 | 0 | 0 | 450.5/1354.0 | 2.0 | 9.07 | 7.68 |

## Pre-Fix Baseline (§1 Repro)
- **R1 (Server Down):** `Unstructured ERR_CONNECTION_REFUSED; browser closed in 0.6s`
- **R2 (Offline Stuck):** `Auto-denied non-TTY stuck prompt and closed at 7.8s`
- **R3 (Live Fast):** `Closed immediately (0s linger) on completion`
- **R4/R5 (Live Slow):** `2/2 runs misattributed slow async Generate click as no-effect`
