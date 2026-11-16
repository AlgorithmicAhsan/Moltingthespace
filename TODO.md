# TODO — SpaceMolt MAS

**Deadline: Friday 2026-11-20.** Owners: **A** = coordinator/planning, **B** = MCP execution/workers (see [decisions.md](decisions.md) D-004).
Mark items `[x]` when done; put your initial after the item if you pick up something unassigned.

## Setup
- [x] Python 3.11 `.venv` + pinned requirements installed
- [x] `verify_local`, `preflight`, MCP discovery and A2A demo all pass
- [x] MCP tool schemas dumped to `logs/mcp_tools.json` (local, untracked)
- [x] Register a **practice** pilot and log in through MCP
- [x] Shared MCP client `mas/mcp_client.py` (schema validation, re-login, masked logging)
- [x] Read-only exploration `mas/explore.py`; findings written up in README.md
- [x] First state-changing actions confirmed by the game: accept mission, undock, travel, mine
- [x] Partner: set up `.venv` and register your own practice pilot (Sobi-Practice-1 / -2; `.env` loader `mas/env.py`)
- [ ] Fill in group number everywhere `Gxx` appears (README, docs/REPORT.md, `--group` for build_zip)
- [x] Groq key works (`python -m examples.groq_plan` → 1 request, 205 tokens recorded)
- [x] Track assessed-run LLM usage separately from development usage (dev runs: `--budget-db logs\budget_dev.sqlite3 --db logs\coordinator_dev.sqlite3`; `scripts/clean_logs.py` reports both ledgers)
- [x] Find a richer asteroid belt than Haven's `commerce_fields` — checked Gold Run mineral fields (worse) and Market Prime (no belt). Finding: Haven's belt **regenerates**; mining *any* ore there gave 33 units in one task. Trade crystals (bid 166–299 cr) make cash-in the best earner.
- [ ] Both: decide the open questions in [decisions.md](decisions.md) (file not in this checkout)

## Mon 11-16 — Shared formats (both)
- [x] Task + result message formats → `mas/contracts.py` (TaskRequest / TaskResult, documented in README)
- [x] **B:** Read `mas/contracts.py` and agree / propose changes before building workers (used as-is; `mine` accepts `ore_item_id="any"`)
- [x] **A:** Coordinator SQLite store `mas/store.py`: `tasks`, `observations`, `missions`, `decisions` + restart recovery (tests: `python -m tests.test_store`)
- [x] **B:** Worker idempotency store: completed `idempotency_key` → stored TaskResult — `mas/idempotency.py` (+ running keys with checkpoints; stub uses it too)

## Tue 11-17 — First real handoff
- [x] **A:** Coordinator service sends a real task over A2A and saves it to SQLite
- [x] **A:** Task status changes (pending → sent → completed/failed/…) are persisted
- [x] **A:** Shared A2A transport `mas/a2a_transport.py` + test stub worker `mas/stub_worker.py`
- [x] **A:** Rule planner (mission plan; also the deterministic baseline) `mas/planner.py`
- [x] **A:** Tested vs stub: full plan, coordinator crash → restart (no double execution), missing worker
- [x] **B:** MCP client: login, session refresh, `get_status`/location query — `mas/game_state.py` parses the text replies (`observe()`); real error codes; 400 s timeout for jumps
- [x] **B:** Validate parameters against the tool schemas before each call (client) + action allow-list (`mas/safety.py`)
- [x] **B:** Mining worker: travel to a belt, mine, report what the game confirmed — `mas/mining_worker.py` (live: 33 units in one task)

## Wed 11-18 — Full loop
- [x] **A:** LLM planner picks the next goal from fresh game state (not stale plans) — `mas/llm_planner.py`
- [x] **A:** Budget limits enforced (300 requests / 250k tokens / 2 requests per minute) via `scripts/budget.py`
- [x] **A:** Live Groq run of the LLM planner against the stub worker — 2 decisions, 1,132 tokens; chose copper_requisition (1,800 cr) over the rule plan's first_cargo (1,000 cr)
- [x] **A:** Restart recovery: rerun unfinished tasks, never repeat completed ones
- [x] **A:** Missing worker / timeout handling (retry with backoff → abandon → pause pilot); retryable failed results re-sent with the same key
- [x] **A:** LLM recovery option **park** (leave a stalled mission, take another) + deposit readings in the options; cash-in step for valuable cargo
- [x] **B:** Trading worker: find a market, sell ore, confirm the sale in game state — `mas/trading_worker.py` (offline tests; live sale of silicon confirmed by probe)
- [x] **B:** Duplicate-sale guard using `idempotency_key` (incl. reply lost after the sale → reconcile from cargo)
- [x] **B:** Safety checks: fuel, cargo, hull; no combat (`mas/safety.py`)
- [x] **Both:** First full loop on the practice pilot: coordinator → A2A → MCP → confirmed result → SQLite
- [x] **Both:** Test killing and restarting each process mid-task (coordinator + mining worker killed live; resumed with the same key)

## Thu 11-19 — Assessed runs
- [ ] Register the two scored pilots `AI26-Gxx-A` / `AI26-Gxx-B` (nebula) — **only once the loop works** (needs two dashboard codes; run `examples\pilot_setup.py register` yourselves)
- [ ] Record each assessed session's start/stop (8 h cap total) — `python -m scripts.runtime start|stop`
- [ ] Watch the profile stats against the targets: earned ≥ 2000, ore ≥ 30, ≥ 1 trade, ≥ 2 systems, spent ≤ 1500, distance ≤ 1500 AU
- [x] **A:** Single-agent baseline: build it — `mas/baseline.py` (+ `scripts/run_summary.py` for the comparison)
- [ ] **A:** Run the baseline for comparison (on a scored pilot's time budget or a practice pilot — decide)
- [x] **A:** Dev baseline run on Sobi-Practice-1 (55 ore, 0 cr earned in the same time; see docs/REPORT.md)
- [ ] **B:** Fix whatever breaks live
- [x] **B:** Live fixes so far: HTTP 429 → one pooled MCP session per pilot; `25/25 [DONE]` progress parsing; server errors on `get_system`/`mine`; stale state after a confirmed turn-in; A2A "still WORKING" replies
- [ ] **Both:** Decide whether the LLM may choose `stop` when only depleted missions are left (it did once in dev) — remove the option in `mas/llm_planner.py` if not
- [ ] Before the first assessed run: commit the work (nothing committed yet) and start from fresh `logs\coordinator.sqlite3` / `logs\budget.sqlite3`

## Fri 11-20 — Submission
- [x] README with exact Windows commands and safe key setup
- [x] Architecture diagram: agents, A2A tasks, MCP calls, memory — [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- [ ] Report: strategy, real outcomes, baseline comparison — draft in [docs/REPORT.md](docs/REPORT.md); fill in assessed numbers
- [x] Cleaned event logs + LLM usage summary (check that no secrets appear) — `python -m scripts.clean_logs --since <assessed start>` (`--since` is required: early dev/test events are in `logs\events.jsonl`)
- [x] Step-by-step run guide — [USAGE.md](USAGE.md)
- [ ] Public profile URLs of both pilots + any exchange-sale evidence
- [ ] Each member rehearses explaining the **other** member's modules
- [x] Build the submission ZIP — `python -m scripts.build_zip --group Gxx` (secret-scanned); rebuild after the assessed runs
