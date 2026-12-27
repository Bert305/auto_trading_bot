# auto_trading_bot

A local, **paper-only** trading research project built around a hypothetical $200 portfolio. It is an engineering exercise. Nothing here is investment advice or evidence of profitability.

**Status: Phase 1, plus Supabase storage.** The trading engine runs on your computer against made-up prices and a mock broker, and saves its records to Supabase. There is no brokerage connection and no live-trading mode.

## Quick start

Requires Python 3.11 or 3.12.

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m trading_bot check
.\.venv\Scripts\python.exe -m trading_bot --storage sqlite simulate
.\.venv\Scripts\python.exe -m pytest
```

macOS/Linux:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m trading_bot check
.venv/bin/python -m trading_bot --storage sqlite simulate
.venv/bin/python -m pytest
```

Use the editable install (`-e`): the program reads `config/` and `migrations/` from this folder. `--storage sqlite` works offline with no setup. Without it the bot uses Supabase, which needs the steps below.

## Supabase setup

**1. Create the tables.** In the Supabase dashboard, open the SQL Editor, paste all of [`migrations/postgres/001_initial.sql`](migrations/postgres/001_initial.sql) and run it. It either finishes completely or changes nothing.

**2. Create a login for the bot.** Run this in the SQL Editor with a long random password of your own. Letters and digits only avoids escaping problems. Do not save the query, because it contains the password.

```sql
create role trading_bot with login noinherit password 'REPLACE_ME';
grant service_role to trading_bot;
```

This keeps the database owner's password off your computer. The bot switches to `service_role` as soon as it connects.

**3. Create `.env`.** Copy `.env.example` to `.env`. In the dashboard choose **Connect**, copy the **Session pooler** string (port 5432), then change the user from `postgres.` to `trading_bot.` and put in the password from step 2:

```text
SUPABASE_DB_URL=postgresql://trading_bot.PROJECT_REF:PASSWORD@POOLER_HOST:5432/postgres
```

**4. Test the connection and security.**

```powershell
.\.venv\Scripts\python.exe -m trading_bot db-check
```

Every line should say PASS. This command only reads.

**5. Confirm row level security yourself.** In the SQL Editor, this must fail with `permission denied for table orders`:

```sql
begin;
set local role anon;
select * from public.orders;
rollback;
```

This should list eight tables, all `true`:

```sql
select relname, relrowsecurity from pg_class
where relnamespace = 'public'::regnamespace and relkind = 'r' order by relname;
```

**6. Test the engine.** Run a simulation, then look at the `orders`, `fills` and `risk_events` tables in the dashboard:

```powershell
.\.venv\Scripts\python.exe -m trading_bot simulate
```

It takes longer than SQLite because each query crosses the internet.

| Message | Likely cause |
|---|---|
| `SUPABASE_DB_URL is not set` | `.env` is missing or not in this folder |
| `not a complete postgresql:// URL` | A symbol in the password needs percent-encoding |
| `password authentication failed` | Wrong password, or the user is missing `.PROJECT_REF` |
| `permission denied to set role` | The `grant` in step 2 was not run |
| `tables missing` | Step 1 was not run in this project |
| `cannot connect` with a timeout | Project is paused, or you used the direct connection on a network without IPv6 |

## Commands

Run each as `python -m trading_bot <command>`.

| Command | What it does |
|---|---|
| `check` | Validates `config/settings.yaml` |
| `db-check` | Tests the Supabase connection, privileges and row level security |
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
| `storage.py` | Storage interface, the queries both databases share, and SQLite |
| `postgres_storage.py` | Supabase connection, transactions and security checks |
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
- **Database outage.** Nothing can be recorded, so no order is sent, exits included. The bot reconnects on the next bar and reloads its state; after three failed bars in a row it stops.
- **Stopping early.** Ctrl+C cancels working entry orders, keeps positions, and prints the report.

## Known limits and untested assumptions

- `AlpacaPaperBroker` is a stub that always raises an error.
- There is no real-time loop yet. Disconnects and sleep gaps are tested only by simulation.
- The offline calendar covers 2026-2027 and cannot know about unscheduled closures.
- Mock fills use the next bar's open plus fixed slippage. Fees, spread and liquidity are not modeled.
- Client-side exits do not run during a database outage. This is acceptable only with the mock broker.
- pandas and NumPy are not used yet; exact decimal arithmetic is enough for these indicators.
- Run one process at a time. There is no lock against two bots sharing a ledger.

## Database security

- **Row level security** is on for all eight tables with no policies, and `anon` and `authenticated` have no privileges. The Supabase advisor may note "RLS enabled, no policy"; that is intended.
- **`service_role`** can read and insert. It can update only the columns that change, such as an order's status. It cannot delete rows, or edit an order's size, a fill, or the daily loss baseline.
- **The bot does not use Supabase API keys.** If nothing else in the project needs the Data API, you can turn it off in the project settings.
- **`.env` stays private.** It is gitignored, and `.claude/settings.json` tells Claude Code not to read it. Never paste it into a chat, and never put these credentials in a dashboard or website.

### Read-only AI access (optional)

The Supabase MCP server lets an AI assistant query the database. Keep it read-only and limited to this project:

```powershell
claude mcp add --scope local --transport http supabase "https://mcp.supabase.com/mcp?project_ref=PROJECT_REF&read_only=true&features=database,docs"
```

It signs in through your browser, so no password goes into the configuration. Leave approval prompts on, and remember that whatever it reads is sent to the AI provider.

## Tests

`python -m pytest` runs against SQLite and skips the PostgreSQL tests. To include them, start a throwaway local server and set `TEST_DATABASE_URL`. The tests refuse any remote host, so they cannot touch your Supabase project.

```powershell
docker run --rm -d --name trading-bot-test-db -e POSTGRES_PASSWORD=test -p 127.0.0.1:54329:5432 postgres:17
$env:TEST_DATABASE_URL = "postgresql://postgres:test@127.0.0.1:54329/postgres"
.\.venv\Scripts\python.exe -m pytest
docker stop trading-bot-test-db
```

## Local files

`data/` holds the log, the kill-switch file and any SQLite database, and is gitignored. Each simulation has its own ledger, so runs do not affect each other. Older SQLite simulations are not copied to Supabase.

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
- [ ] Decide how protective exits should work while the database is down
