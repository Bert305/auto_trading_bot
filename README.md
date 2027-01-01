# auto_trading_bot

A local, **paper-only** trading research project built around a hypothetical $200 portfolio. It is an engineering exercise. Nothing here is investment advice or evidence of profitability.

**Status: Phase 2, first paper session completed.** The engine runs on your computer and saves its records to Supabase. It can trade made-up prices with a mock broker, or real prices in an Alpaca **paper** account. There is no live-trading mode.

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

**1. Create the tables.** In the Supabase dashboard, open the SQL Editor. Paste and run all of [`001_initial.sql`](migrations/postgres/001_initial.sql), then all of [`002_protective_orders.sql`](migrations/postgres/002_protective_orders.sql). Each either finishes completely or changes nothing.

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
| `the database is out of date` | Run `002_protective_orders.sql` |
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
| `simulate --scenario end-of-day` | A position that is sold 10 minutes before the close |
| `simulate --date 2026-11-27` | Any date in 2026-2027; this one closes early |
| `paper --allow-paper-orders` | Trades today's session in your Alpaca paper account (see below) |
| `backtest download` / `backtest run` | Replays past prices (see Backtesting) |
| `dashboard` | Opens the read-only page (see Dashboard) |
| `research --preview` / `research` | Optional AI notes on watchlist news (see AI notes) |
| `scan` | Suggests suitable stocks for the bot to watch; changes nothing |
| `shadow start` / `update` / `status` | Machine learning practice on new days; places no orders |
| `kill-switch on` / `off` / `status` | Blocks new entries, including in simulations |

The default `demo` scenario shows a trailing-stop exit, a crash that fires a broker-held stop and trips the $5 daily loss threshold, and a later entry being refused because of it.

## How it works

```text
market data -> validation -> strategy -> risk gate -> broker (mock or Alpaca paper)
                                             ^             |
                         database <- ledger <- reconciliation
```

The engine runs a full pass after every completed 5-minute bar. In paper mode it also runs a quick pass every 5 seconds that only looks after orders and stops.

| File (`src/trading_bot/`) | Job |
|---|---|
| `config.py` | Loads settings; refuses unknown keys, unsafe values and any non-paper endpoint |
| `scheduler.py` | Exchange sessions, holidays, early closes and the phase of the day |
| `market_data.py` | Data checks (stale, missing, invalid) and the scripted scenarios |
| `strategy.py` | Pure function from bars to BUY_CANDIDATE, HOLD or EXIT_CANDIDATE; its docstring defines a dip episode exactly |
| `risk.py` | Decides whether an entry is allowed and how large it is |
| `portfolio.py` | The $200 virtual ledger, built only from actual fills |
| `broker.py` | Broker interface and the mock broker |
| `alpaca_broker.py` | Alpaca paper orders, calendar and market data, through `alpaca-py` |
| `paper.py` | The real-time loop and its startup checks |
| `reconciliation.py` | Makes local records match the broker; the only way fills are recorded |
| `storage.py` | Storage interface, the queries both databases share, and SQLite |
| `postgres_storage.py` | Supabase connection, transactions and security checks |
| `scanner.py` | Suggests suitable stocks; the bot never reads its result |
| `engine.py` | Runs the steps in order and keeps every position protected |
| `dashboard/` | The read-only page: `data.py` loads and calculates, `app.py` displays |
| `agents/` | Optional AI news notes: `news.py` reads, `model.py` asks within limits, `research.py` checks and saves |
| `backtest/` | Historical data, replay, comparisons and the fixed test rules |
| `reporting.py`, `main.py` | End-of-session report and command line |
| `models.py` | Shared data types |

## Paper trading with Alpaca

**1. Add your keys.** Put your **paper** keys in `.env` as `ALPACA_API_KEY` and `ALPACA_SECRET_KEY`. Use a paper account that only this bot trades in: an unknown position blocks new purchases.

**2. Check the connection.** This only reads:

```powershell
.\.venv\Scripts\python.exe scripts\probe_alpaca.py
```

**3. Test how Alpaca handles stops.** During market hours, this places about $5 of paper orders and then sells what it bought. Do it once before the first session, and read the results in `data/alpaca_probe.txt`. The bot relies on two of them: the fractional stop must be ACCEPTED, and the second sell in part 4 must be REFUSED.

```powershell
.\.venv\Scripts\python.exe scripts\probe_alpaca.py --symbol XYZ --place-orders
```

**4. Choose symbols and switch modes** in `config/settings.yaml`. Heavily traded symbols work best, because the free data comes from one exchange (IEX) and quiet symbols have gaps.

```yaml
mode: paper
paper:
  watchlist: [ABC, XYZ]
```

**5. Start it** from 9:00 AM ET on a trading day. Keep the computer awake, and press Ctrl+C to stop.

```powershell
.\.venv\Scripts\python.exe -m trading_bot paper --allow-paper-orders
```

Many days will have no trades. The strategy needs a 5% dip within about 100 minutes, which is rare in large, calm stocks and ETFs.

### How a position is protected

1. A purchase fills. If only part of it fills, the rest is cancelled so the size is fixed.
2. The bot places a stop at Alpaca, 2% below the entry price. Until then, normally a few seconds, the position has no stop.
3. The trailing stop (3% below the highest price) runs in Python on completed 5-minute bars. The highest price is saved to Supabase on every bar.
4. To sell, the bot cancels the stop, waits for Alpaca to confirm, checks whether the stop filled first, and only then sells what is left.

| If | Then |
|---|---|
| Alpaca refuses a stop | The position is sold right away, and nothing more is bought that day |
| Alpaca refuses a sale | The stop goes back on, and the sale is retried after a minute |
| A stop expires or is cancelled | It is replaced, and nothing is bought until it is working |
| It is 10 minutes before the close | Everything is sold, because Alpaca's fractional stops last only one day |
| Something is still held after the close | It is reported, and gets a new stop at the next open |

## Dashboard

A local page showing the paper account, simulated runs, trades, risk events, backtest results and estimated costs. Install it once, then start it:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dashboard]"
.\.venv\Scripts\python.exe -m trading_bot dashboard
```

It opens at http://127.0.0.1:8501 and rereads the database every minute. Press Ctrl+C in the terminal to stop it. It can run in a second terminal while the bot trades.

- It cannot trade or change settings. Its only button, **Run research**, writes AI notes in a separate process. Its database connection is read-only, so PostgreSQL refuses any write, and the process is not given the Alpaca, Tiingo or AI keys.
- Only this computer can open it. There is no login, so do not put it on the internet or change the address.
- Prices are the ones the bot last saved, not live quotes.
- Fees and slippage on the Costs tab are estimates and are not subtracted from the results.

## AI notes (optional)

`research` reads recent news about your watchlist and has an AI write short notes for you. The bot never reads the notes, and they cannot create, change or stop an order.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[research]"
.\.venv\Scripts\python.exe -m trading_bot research --preview   # free: shows the news and the highest cost
.\.venv\Scripts\python.exe -m trading_bot research             # writes the notes
```

You can also press **Run research** on the dashboard's AI notes tab, where the notes appear. The limits below apply either way. It is off until you choose a provider under `research` in `config/settings.yaml`:

| `provider` | `model` | Cost | Needs |
|---|---|---|---|
| `ollama` | a small model, such as `llama3.2:3b` | Free; runs on this computer, slowly | Ollama installed, then `ollama pull <model>` |
| `anthropic` | `claude-haiku-5-5`, `claude-sonnet-5-6` or `claude-opus-5-6` | Paid per use | `ANTHROPIC_API_KEY` in `.env` |

How it is kept safe:

- The AI only receives a symbol, headlines and summaries. It gets no tools, keys, positions or orders. With `anthropic`, that text is sent to Anthropic; with `ollama`, it stays on this computer.
- News is untrusted. Articles with obvious instructions to an AI are held back. This will not catch every trick, so the main protection is that the AI has nothing to misuse.
- A point is removed if it cites no article or an unknown one, contains a link, or has a number that is not in the articles it cites. A wrong statement can still pass, so read the headline too.
- Each AI call is checked against `max_calls_per_day` and `monthly_cost_limit` first, using its highest possible cost. Days and months are counted in UTC. The limits rely on `data/research/usage.jsonl` and on prices saved in `agents/model.py`, so also set a spending limit in your Anthropic account.
- The same articles are not paid for twice: answers are saved in `data/research/cache`.

## Backtesting

A backtest replays past days through the same engine that trades the paper account. It places no orders and never touches Supabase.

```powershell
.\.venv\Scripts\python.exe -m trading_bot backtest download --period develop
.\.venv\Scripts\python.exe -m trading_bot backtest run --period develop --group watchlist
.\.venv\Scripts\python.exe -m trading_bot backtest run --period develop --group sectors
```

Three more ideas exist only as backtests; the bot does not trade them:

- `backtest rotation`: monthly sector rotation, on daily prices.
- `backtest uptrend`: the dip strategy, buying only stocks above their 200-day average.
- `backtest learn`: machine learning picks the entries. It retrains every quarter on all earlier days and is judged only on days it has not seen. It takes a few minutes and needs `pip install -e ".[ml]"`.

| Strategy | Result |
|---|---|
| Dip-and-recovery (what the bot trades), 2016-2021 | FAIL: lost money, and random entries did better |
| Dip-and-recovery in uptrends only, 2016-2021 | FAIL: lost 0.24% per trade; beat 17.4% of random entries. Dropped |
| Machine learning entries, 2018-2021 | FAIL: beat 100% of 2000 random sets, but lost 0.02% per trade after normal costs and 0.22% after harsh ones |
| Monthly sector rotation, 2016-2021 | FAIL: made money with smaller drops, but its picks were no better than random ones |
| Monthly sector rotation, 2000-2015 (same rule, one run) | FAIL: same pattern; beat 51.8% of random picks and needed 95%. Dropped |

Known data problem: Alpaca's dividend-adjusted prices leave out some payouts, most importantly XLF's $4.44 per share on 2016-09-19, so `backtest rotation --period develop` gives slightly wrong results. The verdict above comes from Tiingo's prices, which include them. `backtest download --period earlier` saves Tiingo's prices for 1998-2021 and compares the two sources. It needs a free `TIINGO_API_TOKEN` in `.env`; the data is for personal use and must not be shared.

Prices are saved in `data/history`, and reports in `data/backtests`. Both are gitignored.

| Period | Years | Use |
|---|---|---|
| `develop` | 2016-2021 | Explore and adjust settings |
| `validate` | 2022-2024 | Check that changes hold up |
| `final` | 2025-2026 | One attempt, with `--final-exam` |

Each report runs at 5 and 15 basis points of slippage per side, adds sale fees, and compares the result with random entries that use the same exits and with buying and holding. The pass marks are fixed in `backtest/plan.py`. Do not change them after seeing results.

A second, separately written version of the exit rules recomputes every trade the engine made, and the run stops if the two disagree.

**Limits**

- The `watchlist` group is biased: those symbols were chosen in December 2026, and several are known past winners. The `sectors` group was chosen by rule instead.
- Inside a 5-minute bar, the order of the high and low is unknown.
- Backtests use prices from all US exchanges. The live bot sees only IEX, so some signals would differ.
- Past results do not predict future ones.

## Machine learning (practice only)

The model learns from past prices and says what it would buy. It cannot place orders. In **shadow mode** it practices on new days, and you see how it would have done.

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[ml]"
.\.venv\Scripts\python.exe -m trading_bot shadow start    # once; takes several minutes
.\.venv\Scripts\python.exe -m trading_bot shadow status   # show the results so far
```

- After that it updates by itself when a `paper` session ends. It first waits until about 4:21 PM ET, because free full-market prices arrive 15 minutes late. `shadow update` does the same by hand. Missed days are filled in.
- `shadow start` downloads prices from 2022 until today, for lessons only. It shows no results for those years, so they stay usable for a fair test later.
- It retrains at the start of every quarter on all earlier days. Each guess uses only prices known at that moment, and a recorded guess is never changed.
- Two trials run side by side, each with its own files, start date and count. They use the same model:

  | Trial | Trades | Learns from | Must beat | Files |
  |---|---|---|---|---|
  | v1 | The original 5 stocks | 14 symbols | 95% of random entries | `data/shadow` |
  | v2 | All 10 stocks | 19 symbols | 97.5% (a second trial is a second chance to get lucky) | `data/shadow-v2` |

- Each is judged once, on its own first 250 trades, which could take a year or more. Until then, good or bad results can be luck. The marks are in `backtest/plan.py`.
- More data can make the model better, but nothing guarantees that it will make money.
- The trials have their own fixed exits and limits, so changing the bot's settings or stock list does not affect them. To try a different idea, add a new trial in `backtest/shadow.py`; never edit a running one.
- The models have learned from 2022-2026, so they must never be scored on those years.
- It learns from full-market prices. The bot's live feed covers one exchange only, so real signals would differ a little.

Results are also on the dashboard's ML practice tab, side by side.

## Safety rules worth knowing

- **Daily loss baseline.** It is the previous session's closing equity, so overnight gaps count. A restart cannot reset it, and the lock lasts all session. It blocks new entries; it does not cap the loss.
- **Exits.** Entry limits, the loss lock and the kill switch never block an exit. A stop becomes a market order when it triggers, so the price can be worse than the stop, especially after a gap.
- **One sell at a time.** The database allows only one working sell order per symbol, so a bug cannot sell the same shares twice.
- **The bot must be running** for the trailing stop and the end-of-day sale. If it stops, only Alpaca's fixed stop remains, and only until the close.
- **Settlement.** Sale proceeds cannot be reused until the next session (T+1).
- **Uncertain orders.** Each order's ID is saved before it is sent. If a submission times out, the bot asks the broker what happened and never resends it.
- **Database outage.** Nothing can be recorded, so no order is sent. Stops already at Alpaca keep working, but trailing stops and the end-of-day sale wait until the database is back. The bot cancels purchases that are still waiting, warns if a position has no stop, and keeps retrying until 30 minutes after the close. It logs the problem once, then every five minutes.
- **Stopping early.** Ctrl+C cancels working purchases, makes sure positions have stops, keeps them, and prints the report.

## Known limits and untested assumptions

- The probe confirmed how Alpaca handles fractional stops, but the bot itself has not yet made a real paper trade. That unfilled stops expire at the close is also unconfirmed.
- Stops trigger on trades across all exchanges, while the bot sees only IEX prices. A stop can fire at a price the bot never saw.
- Paper fills ignore market impact, latency and fees, so real results would differ.
- The lock against running two sessions covers one computer only.
- The offline calendar used by `simulate` covers 2026-2027. Paper mode uses Alpaca's calendar and clock.
- The bot itself uses exact decimal arithmetic. pandas is used only to load backtest files.

## Database security

- **Row level security** is on for all eight tables with no policies, and `anon` and `authenticated` have no privileges. The Supabase advisor may note "RLS enabled, no policy"; that is intended.
- **`service_role`** can read and insert. It can update only the columns that change, such as an order's status. It cannot delete rows, or edit an order's size, a fill, or the daily loss baseline.
- **The bot does not use Supabase API keys.** If nothing else in the project needs the Data API, you can turn it off in the project settings.
- **`.env` stays private.** It is gitignored, and `.claude/settings.json` tells Claude Code not to read it. Never paste it into a chat, and never put these credentials in a dashboard or website.

### Read-only AI access (optional)

Alpaca also has an MCP server, but it can place orders and enables every tool by default. The bot does not use it. If you add it to an AI assistant for research, use paper keys and set `ALPACA_TOOLSETS=assets,stock-data,news`, which leaves out trading.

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

`tests/test_alpaca_live_paper.py` checks the real paper API. It only reads, and runs only when you set `$env:RUN_ALPACA_PAPER_TESTS = "1"`.

## Local files

`data/` holds the log, the kill-switch file and any SQLite database, and is gitignored. Each simulation has its own ledger, so runs do not affect each other. Older SQLite simulations are not copied to Supabase.

## Stock filter

```powershell
.\.venv\Scripts\python.exe -m trading_bot scan
```

It checks every stock at Alpaca and suggests a list of up to 40, including the ones the bot already watches. It takes about 2 minutes, is free, and only runs outside market hours. It answers "can this be traded cheaply and reliably?", not "will it go up?".

| Rule | Why |
|---|---|
| Listed, tradable, fractional shares, $10 or more | The bot buys up to $50 at a time |
| $500M or more traded a day | Easy to buy and sell |
| Average true range of 2% or more | It moves enough to cover costs |
| No leveraged, inverse or volatility funds | The project allows no leverage. They are recognized by name, so check the list |
| A full year of prices under the same company | Tickers get reused, and new stocks have little history |
| At least 95% of the free live prices present | The bot refuses to buy when prices are missing |
| Spread of 0.05% or less | Keeps real costs within what the backtests assume |
| Moves together with at most 5 others when added | So the list is not one big bet |

The bot's own stocks stay on the list even if they fail a rule. The rules are in `scanner.py`. The result is saved in `data/scanner` and shown on the dashboard's Scanner tab. **It never changes what the bot trades**: to use it, copy the list into `config/settings.yaml` yourself. AI notes have their own shorter list under `research`, because each stock with news is a paid call.

## Roadmap: market scanner and strategy research

Goal: find out whether choosing from more stocks, with costs taken into account, can beat the results so far. It grows in stages, and each needs the owner's approval before it starts. Finishing a stage means the tools work, not that a strategy makes money.

| Stage | Stocks | What it adds | Data on Alpaca's free plan |
|---|---|---|---|
| 1 | 10, fixed list | AAPL, AMZN, META, MSFT and IWM; a separate ML trial (v2) | Enough |
| 2 | 25-50, filtered | Filters for volume, relative volume, volatility, ATR, spread, fractional trading and data quality; trials with smaller, volatility-adjusted moves and 1-minute prices | Probably enough if prices are fetched in groups |
| 3 | 100-500, scanner | Ranking, daily lists, unusual volume and momentum, missed opportunities, new ML trials, a Market Scanner tab | Partly: live prices come from one exchange with 1-5% of trading, so rankings need 15-minute-delayed data |
| 4 | 1,000+ | Market regimes, sector momentum, adaptive thresholds, model monitoring | Needs research; the paid plan was $99 a month on 2026-12-30 |

Later ideas for the model: ATR, spread and sector performance as inputs, and a review of missed opportunities. It already uses relative volume, distance from VWAP, momentum, volatility and time of day, and already predicts the return after costs.

Rules for every stage:

- $200, $50 per trade, 3 positions, all risk controls, and paper trading only.
- New ideas become new trials with their own files, count and stricter bar. Nothing changes a running trial or the bot's settings by itself.
- No look-ahead, and no testing on today's winners as if they had been chosen back then (survivorship bias).
- Spreads, slippage and fees are always counted. More trades do not mean more profit.
- No paid data or cloud services without the owner's approval.

A stage is finished when:

- all tests pass, and API use stays within Alpaca's limits
- prices are complete enough, and the scanner runs reliably
- risk controls still work, and trials are recorded separately
- the dashboard matches the saved records
- running costs are written down
- the owner approves the next stage

### Stage 1 checklist

- [x] Check the five new stocks on 2026-12-28 to 30: active, fractional, no missing 5-minute bars, typical spread 0.004%-0.023%
- [x] Fix v1's rules so the bot's settings cannot change it; its recorded guesses are reproduced exactly
- [x] Expand the bot's list to 10
- [x] Add trial v2 and the side-by-side dashboard table
- [x] Run a paper session with 10 stocks (2026-12-31): completed, no errors, no trades
- [x] Review Stage 1 together: approved by the owner on 2027-01-01

### Stage 2 checklist

- [x] 2A: stock filter, real spreads, Scanner tab, and live prices fetched in one request (2027-01-01). Typical spread cost: 0.01% per side, against 0.05% assumed
- [x] Switch the bot to the 40 filtered stocks (2027-01-01); AI notes stay on the first 10
- [ ] Run paper sessions with 40 stocks
- [ ] 2B (not approved yet): one test of smaller dips, sized to each stock's normal moves
- [ ] 2C (not approved yet): ML trial v3 on the filtered list

Running costs for Stage 2A: $0.

Running costs for Stage 1: $0 for data. AI notes can cost up to about twice as much per run, within the same monthly limit.

## Phase 2 checklist

- [x] Supabase storage, restricted role and row level security
- [x] `alpaca-py` adapter with a paper-only endpoint, calendar, clock and IEX data
- [x] Broker-held stops, trailing exits and end-of-day sale
- [x] Real-time loop with explicit opt-in
- [x] Run `002_protective_orders.sql` in Supabase
- [x] Run the order probe during market hours and review the results
- [x] Choose a watchlist
- [x] Complete a first supervised paper session, and compare Alpaca's dashboard with the report
- [x] Day stops end at the close: Alpaca showed a 4:00 PM expiry on every test order (not yet watched on an unfilled stop)

## Phase 6 checklist

Reliability review. Everything here runs offline in `tests/test_reliability.py` and the older tests; nothing is sent to Alpaca.

- [x] Restarts: runs that never closed are marked "Interrupted" at the next start
- [x] Database outage while holding a position: stop kept, nothing sold twice, end-of-day sale still made afterwards
- [x] Whole network down, and connections that drop again while recovering
- [x] Unexpected errors: recorded as "Failed", with open positions named in the terminal
- [x] Early closes, partly filled sales and stops, dead price feed, kill switch, duplicate orders, overnight positions
- [x] Run a paper session on the updated bot (2026-12-30, including 55 minutes asleep)

## Phase 4 checklist

- [x] News reader, AI notes, limits, saved answers and checks
- [x] Tests that the AI code and the trading code never import each other
- [x] Dashboard tab
- [x] Choose Ollama or Claude (Claude Opus 5.6)
- [x] Add `ANTHROPIC_API_KEY` to `.env`
- [ ] Write the first real notes and compare them with the articles

## Phase 5 checklist

Done before Phase 4 (AI research, optional) because it is more useful now.

- [x] Read-only database connection, checked against Supabase
- [x] Page with portfolio, positions, signals, orders, fills, risk events, sessions, backtests and costs
- [x] Open it yourself and check it against a session report (2026-12-29: matched)
- [x] Watch it during a live paper session (2026-12-31)

## Phase 3 checklist

- [x] Price history downloader and data checks
- [x] Replay through the real engine, with slippage and fees
- [x] Report with random-entry and buy-and-hold comparisons
- [x] Run the 2016-2021 period and review it together: dip-and-recovery FAILED
- [x] Decide what to try next: a slower idea, monthly sector rotation
- [x] Test sector rotation on 2016-2021: FAILED
- [x] Get 1999-2015 prices and compare the source with Alpaca: found payouts missing from Alpaca's data
- [x] Run sector rotation once on 1999-2015 prices: FAILED, idea dropped
- [x] Test dips in an uptrend on 2016-2021: FAILED, idea dropped
- [x] Test machine learning entries on 2018-2021: FAILED, but far better than random entries
- [x] Build ML shadow mode; its trades match the backtest exactly on October-December 2021
- [x] Switch shadow mode on (2026-12-30)
- [ ] Judge shadow mode at 250 trades
- [ ] Recheck trades with 1-minute bars, and compare IEX with full-market signals
- [ ] Run the 2022-2024 period to see whether the results hold up
- [ ] Run the 2025-2026 final exam, once
- [ ] Decide whether the strategy continues, changes or stops
