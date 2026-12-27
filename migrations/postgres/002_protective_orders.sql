-- Protective stop orders. Run once in the Supabase SQL Editor, after 001.
-- One transaction: it finishes completely or changes nothing.
--
-- Row level security, policies and privileges are not touched. The existing
-- table-level SELECT and INSERT grants cover the new columns, and UPDATE stays
-- limited to status columns, so a saved stop price can never be edited.

BEGIN;

ALTER TABLE public.orders
    ADD COLUMN stop_price    NUMERIC CHECK (stop_price > 0 AND stop_price < 'Infinity'),
    ADD COLUMN time_in_force TEXT NOT NULL DEFAULT 'DAY' CHECK (time_in_force IN ('DAY', 'GTC')),
    ADD COLUMN purpose       TEXT CHECK (purpose IN ('ENTRY', 'STOP', 'EXIT'));

UPDATE public.orders SET purpose = CASE side WHEN 'BUY' THEN 'ENTRY' ELSE 'EXIT' END;

ALTER TABLE public.orders
    ALTER COLUMN purpose SET NOT NULL,
    DROP CONSTRAINT orders_order_type_check,
    DROP CONSTRAINT orders_check,  -- the old "only LIMIT has a limit price" rule
    ADD CONSTRAINT orders_order_type_check
        CHECK (order_type IN ('LIMIT', 'MARKET', 'STOP', 'STOP_LIMIT')),
    ADD CONSTRAINT orders_limit_price_matches_type
        CHECK ((order_type IN ('LIMIT', 'STOP_LIMIT')) = (limit_price IS NOT NULL)),
    ADD CONSTRAINT orders_stop_price_matches_type
        CHECK ((order_type IN ('STOP', 'STOP_LIMIT')) = (stop_price IS NOT NULL)),
    ADD CONSTRAINT orders_purpose_matches_side
        CHECK ((purpose = 'ENTRY') = (side = 'BUY'));

-- At most one working sell per symbol, whatever the Python code does.
CREATE UNIQUE INDEX idx_orders_one_working_sell ON public.orders (strategy_id, symbol)
    WHERE side = 'SELL'
      AND status IN ('PENDING_SUBMIT', 'UNKNOWN', 'ACCEPTED', 'PARTIALLY_FILLED');

COMMIT;
