# USAGE — how to run Moltingthespace

Step-by-step runbook for Windows. Overview, design and game notes are in [README.md](README.md);
diagrams in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

All commands run from the repo folder with the virtual environment active:
```cmd
cd /d <path-to-repo>
.venv\Scripts\activate
```

---

## 1. One-time setup

```cmd
py -3.11 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
python -m scripts.verify_local
```

### `.env`
```cmd
copy .env.example .env
notepad .env
```
Fill in `GROQ_API_KEY` (your own key), and optionally `PILOT_1_USERNAME` / `PILOT_2_USERNAME`.
`.env` is git-ignored and never zipped. A variable already set in the shell wins over `.env`.

### Pilots
Passwords live **only** in Windows Credential Manager — never in `.env` or any file.

| You want to… | Command |
|---|---|
| create a new pilot (needs a dashboard registration code, typed hidden) | `python examples\pilot_setup.py register --username <name> --empire nebula` |
| store the password of a pilot that already exists | `python examples\pilot_setup.py status --username <name>` → type password → answer `y` |
| check a pilot logs in | `python examples\pilot_setup.py status --username <name>` |

Replace `<name>` **including the `< >`**. Registration is permanent — never retry blindly.
Practice on practice pilots; the scored pilots `TeamSpirit-P1-A` / `TeamSpirit-P2-A` must stay fresh until the assessed runs.

### Check everything works (no game actions)
```cmd
python -m tests.test_game_state
python -m tests.test_workers
python -m tests.test_full_loop
python -m tests.test_store
python -m tests.test_llm_planner
python -m mas.explore --pilot <practice-pilot>          :: read-only; raw replies -> logs\explore\
```

---

## 2. Development run (practice pilot)

Open **three** terminals (venv active in each).

```cmd
:: terminal 1
python -m mas.mining_worker --port 9101

:: terminal 2
python -m mas.trading_worker --port 9102

:: terminal 3
python -m mas.coordinator --pilot <practice-pilot> --mining-url http://127.0.0.1:9101 --trading-url http://127.0.0.1:9102 --db logs\coordinator_dev.sqlite3 --budget-db logs\budget_dev.sqlite3 --max-tasks 10
```
Always pass the `_dev` databases for practice so the assessed ledgers stay clean.

Watch it: the coordinator prints each decision (`rule` / `llm` / `rule-fallback`), each task sent (`->`) and each
result (`<-`). Everything is also in `logs\events.jsonl`.

Stop: Ctrl+C in each window (safe at any time — see section 5).

### Coordinator options
| Flag | Default | Meaning |
|---|---|---|
| `--pilot NAME` | `.env` pilots | repeat for two pilots |
| `--planner llm\|rule` | `llm` | `rule` = deterministic, no Groq calls |
| `--max-tasks N` | 20 | stop after N tasks |
| `--stale-after S` | 300 | re-observe if the last state is older than S seconds |
| `--max-attempts N` | 3 | sends per task before giving up |
| `--retry-wait S` | 5 | back-off base between attempts |
| `--db PATH` | `logs\coordinator.sqlite3` | coordinator memory |
| `--budget-db PATH` | `logs\budget.sqlite3` | LLM budget ledger |
| `--trading-url URL` | none | without it: no selling / market / travel tasks |

### Worker options
`--port N` and `--db PATH` (the worker's idempotency store; default `logs\worker_<role>.sqlite3`).
If you start a **new** coordinator DB for the same pilot, give the workers new `--db` files too, otherwise
intents that already ran come back as `duplicate`.

---

## 3. Assessed runs (scored pilots)

```cmd
:: once, before the first assessed run: start from empty assessed ledgers
del logs\coordinator.sqlite3* logs\budget.sqlite3* logs\worker_mining.sqlite3* logs\worker_trading.sqlite3*

python -m scripts.runtime start                 :: starts the 8 h clock

:: terminals 1 and 2: the two workers as in section 2
:: terminal 3:
python -m mas.coordinator --pilot TeamSpirit-P1-A --pilot TeamSpirit-P2-A --mining-url http://127.0.0.1:9101 --trading-url http://127.0.0.1:9102 --explore first --max-tasks 80

python -m scripts.runtime stop                  :: ALWAYS stop the clock when you stop playing
python -m scripts.runtime status                :: minutes used / left
python -m scripts.budget                        :: assessed LLM requests / tokens
python -m scripts.run_summary --db logs\coordinator.sqlite3
```
Note the UTC time of the first `runtime start` — `clean_logs` needs it as `--since`.

**Why `--explore first`:** profile counters are summed over both pilots. A practice pilot showed one Haven →
Market Prime jump as **419 distance** and **2 systems explored**. One pilot's round trip (~830) fits the 1,500 cap;
two round trips (~1,660) would drop the distance score from 3 to 1. Systems explored only needs ≥ 2 combined.
**Why `--max-tasks 80`:** the default 20 is shared by both pilots; the practice pilot needed ~1 h for 2.8K cr.

Check progress on both public profiles against the targets:
earned ≥ 2,000 · ore ≥ 30 · ≥ 1 trade/exchange sale · ≥ 2 systems · spent ≤ 1,500 · distance ≤ 1,500 AU.

---

## 4. Baseline (single agent, for the comparison)

One process, no A2A, no LLM — rule planner + the same game code in-process:
```cmd
python -m mas.baseline --pilot <pilot> --db logs\baseline.sqlite3 --max-tasks 30
python -m scripts.run_summary --db logs\coordinator.sqlite3 --db logs\baseline.sqlite3
```
Don't run the baseline and the MAS on the **same** pilot at the same time.

---

## 5. Failure drills (demo)

| Drill | Do | Expect |
|---|---|---|
| Coordinator crash | Ctrl+C the coordinator mid-task, start the same command again | `Recovering 1 unfinished task(s)`; same task id + key re-sent; worker returns the stored result or resumes (`worker.resume` in the log) |
| Worker crash | close a worker window mid-task, start it again | coordinator prints `!! … unreachable`, retries with back-off, then continues |
| Worker missing | start only the coordinator | 3 attempts → task abandoned → `paused after 3 consecutive failures` |
| No LLM | remove `GROQ_API_KEY` / use `--planner rule` | decisions marked `rule-fallback` / `rule`, no budget used |

A sale, mission acceptance or turn-in is never repeated: workers checkpoint before those steps and reconcile with
the game after any crash.

---

## 6. Submission

```cmd
python -m scripts.clean_logs --since <first assessed start, e.g. 2026-11-19T08:00>
python -m scripts.build_zip --group TeamSpirit
```
- `clean_logs` writes `submission\logs\` (events, LLM usage for both ledgers, run summary) and **deletes its output**
  if it finds the Groq key, a stored pilot password or a secret-looking string. `--since` is required — the early
  development/test events are in the same log.
- `build_zip` writes `dist\Moltingthespace_TeamSpirit.zip` from the repo files + `submission\`; it never includes `.env`,
  `logs\`, databases or `.venv`, and refuses to build if a secret is found. Add `--pilot <name>` for any extra pilot
  whose password should be checked.

---

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `no_credentials` / "No password in Windows Credential Manager" | store it: `python examples\pilot_setup.py status --username <name>` |
| `MCPError -32603`, "Session termination failed: 429" | the game is rate-limiting sessions. Don't run probes/explore on a pilot while its workers run; restart the workers if it persists |
| `rejected` with `constraint` | the task needed a jump with `allow_jump=false`, or broke another constraint — by design |
| `partial` with `depleted` | the belt ran dry; the LLM chooses retry / move / park / pause next |
| Port already in use | an old worker is still running: close it, or use `--port` and pass the new URL to the coordinator |
| Everything comes back `duplicate` | new coordinator DB with old worker DBs — see section 2 |
| `UnicodeEncodeError` printing | `set PYTHONIOENCODING=utf-8` |
| Need live output in a log file | `set PYTHONUNBUFFERED=1` |
