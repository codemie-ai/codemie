# Verification scenarios — EPMCDME-17300

5 scenarios

| ID | Title | Priority | Layer | Covers |
|---|---|---|---|---|
| EPMCDME-17300_TC_001 | Drift seed: rollup, live and Sessions tab agree for Last 30 days | P1 | e2e_api | AC1 |
| EPMCDME-17300_TC_002 | Session with first hook on day D and usage only on D+1 counts once | P2 | e2e_api | AC3 |
| EPMCDME-17300_TC_003 | Moving a session's start earlier by 2 days keeps rollup equal to live | P2 | e2e_api | AC4, AC8 |
| EPMCDME-17300_TC_004 | Rebuild from empty day state restores rollup parity | P2 | e2e_db | AC5 |
| EPMCDME-17300_TC_005 | Sessions, cost, turns and tool calls match between rollup and live Overview | P2 | e2e_api | AC1 |

### EPMCDME-17300_TC_001 — Drift seed: rollup, live and Sessions tab agree for Last 30 days

**Preconditions**

- local backend running at HEAD
- CLI analytics enabled for project demo
- synthetic drift and control sessions seeded

1. GET overview last_30_days with include_class_lists=false&include_buckets=false → rollup total_sessions returned
2. GET overview with include_class_lists=true&include_buckets=true → live total_sessions equals rollup
3. GET sessions per_page=1 → total equals the same count

- Verification: compare the three session counts
- Disposition: automate — local API check, deterministic

### EPMCDME-17300_TC_002 — Session with first hook on day D and usage only on D+1 counts once

**Preconditions**

- local backend running at HEAD
- CLI analytics enabled for project demo
- synthetic drift and control sessions seeded

1. seed a session whose first hook is on D and only usage event on D+1 → events accepted
2. wait for rollup refresh and compare rollup, live, Sessions total → all three equal and grew by one

- Verification: compare counts before and after
- Disposition: automate — local API check, deterministic

### EPMCDME-17300_TC_003 — Moving a session's start earlier by 2 days keeps rollup equal to live

**Preconditions**

- local backend running at HEAD
- CLI analytics enabled for project demo
- synthetic drift and control sessions seeded

1. send an older event for an existing session so its start moves 2 days earlier → events accepted
2. wait for refresh and compare rollup, live, Sessions total → equal, no duplicate session

- Verification: compare counts after move
- Disposition: automate — local API check, deterministic

### EPMCDME-17300_TC_004 — Rebuild from empty day state restores rollup parity

**Preconditions**

- local backend running at HEAD
- CLI analytics enabled for project demo
- synthetic drift and control sessions seeded
- local Postgres reachable

1. delete rows of codemie_analytics.user_rollup_day_state in the local database → rows removed
2. wait for the rollup job to rebuild, then compare rollup and live → rollup equals live

- Verification: compare after rebuild; count rows restored
- Disposition: automate — local API check, deterministic

### EPMCDME-17300_TC_005 — Sessions, cost, turns and tool calls match between rollup and live Overview

**Preconditions**

- local backend running at HEAD
- CLI analytics enabled for project demo
- synthetic drift and control sessions seeded

1. GET rollup and live overview for Last 30 days → both return kpis
2. compare total_sessions, total_cost_usd, total_turns, total_tool_calls → all four equal (cost may be 0 on both if the model is unpriced)

- Verification: field by field equality
- Disposition: automate — local API check, deterministic

