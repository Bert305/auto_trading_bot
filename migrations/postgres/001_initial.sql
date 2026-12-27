-- PostgreSQL / Supabase schema. Run once in the Supabase SQL Editor.
--
-- Everything is one transaction: if any statement fails, nothing is created.
-- Running it a second time fails with "already exists" and changes nothing.
--
-- NUMERIC has no (precision, scale) on purpose: NUMERIC(20, 8) would silently
-- round values. PostgreSQL NUMERIC also accepts NaN and Infinity, and sorts
-- NaN above everything, so "x > 0" alone would let NaN in. The upper bound
-- "< 'Infinity'" rejects both.

BEGIN;

CREATE TABLE public.strategy_runs (
    run_id       TEXT PRIMARY KEY CHECK (run_id <> ''),
    strategy_id  TEXT NOT NULL CHECK (strategy_id <> ''),
    mode         TEXT NOT NULL CHECK (mode IN ('dry_run', 'paper')),  -- no live mode
    started_at   TIMESTAMPTZ NOT NULL,
    finished_at  TIMESTAMPTZ,
    status       TEXT NOT NULL
                 CHECK (status IN ('RUNNING', 'COMPLETED', 'INTERRUPTED', 'FAILED'))
);

CREATE TABLE public.market_bars (
    symbol       TEXT NOT NULL CHECK (symbol <> ''),
    bar_start    TIMESTAMPTZ NOT NULL,
    bar_end      TIMESTAMPTZ NOT NULL,
    open         NUMERIC NOT NULL,
    high         NUMERIC NOT NULL CHECK (high < 'Infinity'),
    low          NUMERIC NOT NULL CHECK (low > 0),
    close        NUMERIC NOT NULL,
    volume       BIGINT NOT NULL CHECK (volume >= 0),
    run_id       TEXT NOT NULL REFERENCES public.strategy_runs (run_id),
    PRIMARY KEY (run_id, symbol, bar_start),
    CHECK (bar_end > bar_start),
    CHECK (open BETWEEN low AND high AND close BETWEEN low AND high)
);

CREATE TABLE public.signals (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES public.strategy_runs (run_id),
    symbol       TEXT NOT NULL CHECK (symbol <> ''),
    bar_end      TIMESTAMPTZ NOT NULL,
    action       TEXT NOT NULL CHECK (action IN ('BUY_CANDIDATE', 'HOLD', 'EXIT_CANDIDATE')),
    price        NUMERIC NOT NULL CHECK (price > 0 AND price < 'Infinity'),
    reason       TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    UNIQUE (strategy_id, symbol, bar_end, action)
);

CREATE TABLE public.orders (
    client_order_id TEXT PRIMARY KEY CHECK (client_order_id <> ''),  -- idempotency key
    broker_order_id TEXT UNIQUE,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES public.strategy_runs (run_id),
    session_date DATE NOT NULL,
    symbol       TEXT NOT NULL CHECK (symbol <> ''),
    side         TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    order_type   TEXT NOT NULL CHECK (order_type IN ('LIMIT', 'MARKET')),
    qty          NUMERIC NOT NULL CHECK (qty > 0 AND qty < 'Infinity'),
    limit_price  NUMERIC CHECK (limit_price > 0 AND limit_price < 'Infinity'),
    filled_qty   NUMERIC NOT NULL DEFAULT 0,
    status       TEXT NOT NULL CHECK (status IN (
                     'PENDING_SUBMIT', 'UNKNOWN', 'ACCEPTED', 'PARTIALLY_FILLED', 'FILLED',
                     'CANCELED', 'REJECTED', 'EXPIRED', 'NOT_FOUND')),
    reason       TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL,
    -- Insertion order. SQLite provides this as its built-in rowid.
    seq          BIGINT GENERATED ALWAYS AS IDENTITY,
    CHECK ((order_type = 'LIMIT') = (limit_price IS NOT NULL)),
    CHECK (filled_qty >= 0 AND filled_qty <= qty),
    CHECK (status <> 'FILLED' OR filled_qty = qty)
);
CREATE INDEX idx_orders_strategy_status ON public.orders (strategy_id, status);

CREATE TABLE public.fills (
    fill_id         TEXT PRIMARY KEY CHECK (fill_id <> ''),  -- a fill is recorded once
    client_order_id TEXT NOT NULL REFERENCES public.orders (client_order_id),
    strategy_id  TEXT NOT NULL,
    symbol       TEXT NOT NULL CHECK (symbol <> ''),
    side         TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    qty          NUMERIC NOT NULL CHECK (qty > 0 AND qty < 'Infinity'),
    price        NUMERIC NOT NULL CHECK (price > 0 AND price < 'Infinity'),
    filled_at    TIMESTAMPTZ NOT NULL,
    seq          BIGINT GENERATED ALWAYS AS IDENTITY
);

CREATE TABLE public.positions_snapshots (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES public.strategy_runs (run_id),
    symbol       TEXT NOT NULL CHECK (symbol <> ''),
    qty          NUMERIC NOT NULL CHECK (qty > 0 AND qty < 'Infinity'),  -- long only
    avg_price    NUMERIC NOT NULL CHECK (avg_price > 0 AND avg_price < 'Infinity'),
    mark_price   NUMERIC NOT NULL CHECK (mark_price > 0 AND mark_price < 'Infinity'),
    peak_price   NUMERIC NOT NULL CHECK (peak_price > 0 AND peak_price < 'Infinity'),
    opened_at    TIMESTAMPTZ NOT NULL,
    captured_at  TIMESTAMPTZ NOT NULL
);
CREATE INDEX idx_snapshots_symbol ON public.positions_snapshots (strategy_id, symbol, id);

CREATE TABLE public.daily_performance (
    strategy_id     TEXT NOT NULL,
    session_date    DATE NOT NULL,
    baseline_equity NUMERIC NOT NULL CHECK (baseline_equity >= 0 AND baseline_equity < 'Infinity'),
    ending_equity   NUMERIC NOT NULL CHECK (ending_equity >= 0 AND ending_equity < 'Infinity'),
    realized_pnl    NUMERIC NOT NULL
                    CHECK (realized_pnl > '-Infinity' AND realized_pnl < 'Infinity'),
    unrealized_pnl  NUMERIC NOT NULL
                    CHECK (unrealized_pnl > '-Infinity' AND unrealized_pnl < 'Infinity'),
    loss_locked     BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at      TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (strategy_id, session_date)
);

CREATE TABLE public.risk_events (
    id           BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    strategy_id  TEXT NOT NULL,
    run_id       TEXT NOT NULL REFERENCES public.strategy_runs (run_id),
    kind         TEXT NOT NULL CHECK (kind <> ''),
    severity     TEXT NOT NULL CHECK (severity IN ('INFO', 'WARNING', 'CRITICAL')),
    symbol       TEXT,
    message      TEXT NOT NULL,
    occurred_at  TIMESTAMPTZ NOT NULL
);

-- --- Security ---------------------------------------------------------------
-- RLS on with no policies means "no rows" for every role except those that
-- bypass RLS (service_role and the owner). Supabase's advisor may list these
-- as "RLS enabled, no policy"; that is intended.
ALTER TABLE public.strategy_runs       ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.market_bars         ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.signals             ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.orders              ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.fills               ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.positions_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.daily_performance   ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.risk_events         ENABLE ROW LEVEL SECURITY;

-- Supabase may grant ALL on new tables by default, service_role included, so
-- start from nothing and add back only what the bot uses.
REVOKE ALL ON TABLE
    public.strategy_runs, public.market_bars, public.signals, public.orders, public.fills,
    public.positions_snapshots, public.daily_performance, public.risk_events
FROM PUBLIC, anon, authenticated, service_role;

GRANT SELECT, INSERT ON TABLE
    public.strategy_runs, public.market_bars, public.signals, public.orders, public.fills,
    public.positions_snapshots, public.daily_performance, public.risk_events
TO service_role;

-- No DELETE or TRUNCATE anywhere. UPDATE is limited to columns that legitimately
-- change, so an order's size or a day's loss baseline can never be rewritten.
GRANT UPDATE (finished_at, status) ON public.strategy_runs TO service_role;
GRANT UPDATE (broker_order_id, filled_qty, status, updated_at) ON public.orders TO service_role;
GRANT UPDATE (ending_equity, realized_pnl, unrealized_pnl, loss_locked, updated_at)
    ON public.daily_performance TO service_role;

REVOKE ALL ON SEQUENCE
    public.signals_id_seq, public.orders_seq_seq, public.fills_seq_seq,
    public.positions_snapshots_id_seq, public.risk_events_id_seq
FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE ON SEQUENCE
    public.signals_id_seq, public.orders_seq_seq, public.fills_seq_seq,
    public.positions_snapshots_id_seq, public.risk_events_id_seq
TO service_role;

COMMIT;
