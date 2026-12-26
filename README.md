# auto_trading_bot

A local, **paper-only** trading research project built around a hypothetical $200 portfolio. It is an engineering exercise. Nothing here is investment advice or evidence of profitability.

**Status: Phase 1.** Everything runs offline against made-up prices and a mock broker. There is no brokerage connection and no live-trading mode.

## Quick start

Requires Python 3.11 or 3.12.

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m trading_bot check
.\.venv\Scripts\python.exe -m trading_bot simulate
.\.venv\Scripts\python.exe -m pytest
```

macOS/Linux:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m trading_bot check
.venv/bin/python -m trading_bot simulate
.venv/bin/python -m pytest
```

Use the editable install (`-e`): the program reads `config/` and `migrations/` from this folder. No `.env` file is needed in Phase 1.

## Commands

Run each as `python -m trading_bot <command>`.

| Command | What it does |
|---|---|
| `check` | Validates `config/settings.yaml` |
| `session` | Shows today's or the next exchange session in Eastern Time |
| `simulate` | Runs a full session instantly, at any time of day |
| `simulate --scenario flat` | A day with no trades |
| `simulate --scenario overnight` | Ends with positions still open |
| `simulate --date 2026-11-27` | Any date in 2026-2027; this one closes early |
| `kill-switch on` / `off` / `status` | Blocks new entries, including in simulations |

The default `demo` scenario shows a trailing-stop exit, a crash that trips the $5 daily loss threshold, and a later entry being refused because of it.

## How it works

```text
market data -> validation -> strategy -> risk gate -> mock broker
                                             ^             |
                         database <- ledger <- reconciliation
```

The engine repeats these steps after every completed 5-minute bar.

| File (`src/trading_bot/`) | Job |
|---|---|
| `config.py` | Loads settings; refuses unknown keys, unsafe values and any non-paper endpoint |
| `scheduler.py` | Exchange sessions, holidays, early closes and the phase of the day |
| `market_data.py` | Data checks (stale, missing, invalid) and the scripted scenarios |
| `strategy.py` | Pure function from bars to BUY_CANDIDATE, HOLD or EXIT_CANDIDATE; its docstring defines a dip episode exactly |
| `risk.py` | Decides whether an entry is allowed and how large it is |
| `portfolio.py` | The $200 virtual ledger, built only from actual fills |
| `broker.py` | Broker interface, mock broker, and the Alpaca stub |
| `reconciliation.py` | Makes local records match the broker; the only way fills are recorded |
| `storage.py` | Storage interface and SQLite implementation |
| `engine.py` | Runs the steps in order |
| `reporting.py`, `main.py` | End-of-session report and command line |
| `models.py` | Shared data types |

## Safety rules worth knowing

- **Daily loss baseline.** It is the previous session's closing equity, so overnight gaps count. A restart cannot reset it, and the lock lasts all session. It blocks new entries; it does not cap the loss.
- **Exits.** Entry limits, the loss lock and the kill switch never block an exit. An exit signal is still not a guaranteed fill or price.
- **Client-side exits depend on uptime.** Stops here exist only while the program is running, so they are allowed only with the mock broker. A real adapter must offer broker-held protection or the entry is refused.
- **Overnight.** Positions are never liquidated automatically. An unprotected position is reported, and it blocks new entries the next session. Prices can gap past any stop level while the market is closed.
- **Settlement.** Sale proceeds cannot be reused until the next session (T+1).
- **Uncertain orders.** Each order's ID is saved before it is sent. If a submission times out, the bot asks the broker what happened and never resends it.
- **Stopping early.** Ctrl+C cancels working entry orders, keeps positions, and prints the report.

## Known limits and untested assumptions

- `AlpacaPaperBroker` is a stub that always raises an error.
- There is no real-time loop yet. Disconnects and sleep gaps are tested only by simulation.
- The offline calendar covers 2026-2027 and cannot know about unscheduled closures.
- Mock fills use the next bar's open plus fixed slippage. Fees, spread and liquidity are not modeled.
- pandas and NumPy are not used yet; exact decimal arithmetic is enough for these indicators.
- Run one process at a time. There is no lock against two bots sharing a ledger.

## Local files

`data/` holds the SQLite database, log and kill-switch file, and is gitignored. Each simulation has its own ledger inside the database, so runs do not affect each other.

## Phase 2 checklist

- [ ] Create Alpaca **paper** keys and put them in `.env`
- [ ] Pin `alpaca-py` and check its current methods against the documentation
- [ ] Confirm which order types work for fractional shares. Alpaca's fractional-trading page lists limit and stop orders, but its disclaimer says market orders only
- [ ] Decide how positions are protected. Day-only stops do not cover overnight
- [ ] Check what the free market data feed includes, and how delayed or sparse it is
- [ ] Replace the offline calendar with Alpaca's calendar and clock
- [ ] Add a `paper` mode with explicit opt-in, credential checks and the paper endpoint guard
- [ ] Build the real-time loop: polling, reconnects, sleep/wake, single-instance lock
- [ ] Implement `AlpacaPaperBroker`, and test timeouts, partial fills and restarts against it
- [ ] Choose a real watchlist and verify each symbol is tradable and fractionable
- [ ] Add the PostgreSQL migration (`NUMERIC`, `TIMESTAMPTZ`), Supabase adapter and a restricted database role
