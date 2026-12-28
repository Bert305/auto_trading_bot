"""Find out how Alpaca PAPER trading really treats fractional stop orders.

    python scripts/probe_alpaca.py                              read-only check
    python scripts/probe_alpaca.py --symbol XYZ --place-orders  about $5 of paper orders

This is a standalone experiment. It does not use the bot's ledger or database.
It only ever connects to the paper endpoint, refuses to start if the account
already has a position or open order in the symbol, and at the end cancels its
own orders and sells what it bought.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

from alpaca.common.exceptions import APIError
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestTradeRequest
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (
    GetOrdersRequest,
    LimitOrderRequest,
    MarketOrderRequest,
    ReplaceOrderRequest,
    StopLimitOrderRequest,
    StopOrderRequest,
)
from dotenv import load_dotenv
from requests import RequestException

from trading_bot.config import PAPER_ENDPOINT, PROJECT_ROOT, assert_paper_endpoint

BUDGET = Decimal("5")
CENT = Decimal("0.01")
REPORT = PROJECT_ROOT / "data" / "alpaca_probe.txt"
FINISHED = {"filled", "canceled", "expired", "rejected", "replaced"}


class ProbeStopped(RuntimeError):
    """The experiment cannot safely continue. Cleanup still runs."""


def patient(send, wait: float = 2.0):
    """Repeat a READ after a server error or dropped connection. Never an order."""

    def request(method, url, **options):
        for attempts_left in (3, 2, 1, 0):
            retry = method.upper() == "GET" and attempts_left
            try:
                response = send(method, url, timeout=15, **options)
            except RequestException:
                if not retry:
                    raise
            else:
                if response.status_code < 500 or not retry:
                    return response
            time.sleep(wait)

    return request


def connect() -> tuple[TradingClient, StockHistoricalDataClient]:
    load_dotenv(PROJECT_ROOT / ".env")
    key, secret = os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY")
    if not key or not secret:
        raise ProbeStopped("ALPACA_API_KEY or ALPACA_SECRET_KEY is empty or missing in .env")
    trading = TradingClient(key, secret, paper=True)
    assert_paper_endpoint(str(getattr(trading._base_url, "value", trading._base_url)))
    data = StockHistoricalDataClient(key, secret)
    for client in (trading, data):
        # The SDK sets no timeout, and it resends requests (orders too) after a 504.
        client._retry = 0
        client._session.request = patient(client._session.request)
    return trading, data


class Probe:
    def __init__(self, trading, data, symbol: str, wait: float = 1.0) -> None:
        self.trading, self.data, self.symbol, self.wait = trading, data, symbol, wait
        self.client_ids: list[str] = []
        self.lines: list[str] = []

    def say(self, text: str) -> None:
        print(text, flush=True)
        self.lines.append(text)

    # --- helpers -----------------------------------------------------------
    def new_id(self) -> str:
        self.client_ids.append(f"probe-{uuid.uuid4().hex}")  # remembered BEFORE sending
        return self.client_ids[-1]

    def submit(self, kind, qty: Decimal, side: OrderSide, tif=TimeInForce.DAY, **prices):
        return self.trading.submit_order(
            kind(symbol=self.symbol, qty=float(qty), side=side, time_in_force=tif,
                 client_order_id=self.new_id(), **{k: float(v) for k, v in prices.items()})
        )

    def attempt(self, label: str, action):
        """Run something that Alpaca may refuse, and record what it said."""
        try:
            order = action()
        except APIError as exc:
            self.say(f"  REFUSED   {label}: HTTP {exc.status_code} {exc}")
            return None
        order = self.settle(order, seconds=3, until=FINISHED)
        word = "REJECTED " if order.status.value == "rejected" else "ACCEPTED "
        self.say(f"  {word} {label}: status {order.status.value}")
        return None if order.status.value == "rejected" else order

    def settle(self, order, seconds: float, until: set[str]):
        """Poll an order until it reaches one of the given states or time runs out."""
        deadline = time.monotonic() + seconds
        while order.status.value not in until and time.monotonic() < deadline:
            time.sleep(self.wait)
            order = self.trading.get_order_by_id(order.id)
        return order

    def cancel(self, order) -> bool:
        started = time.monotonic()
        try:
            self.trading.cancel_order_by_id(order.id)
        except APIError as exc:
            self.say(f"            cancel refused: {exc}")
        order = self.settle(order, 30, FINISHED)
        self.say(f"            cancel took {time.monotonic() - started:.1f}s, "
                 f"final status {order.status.value}")
        return order.status.value in FINISHED

    def must_cancel(self, order) -> None:
        if order is not None and not self.cancel(order):
            raise ProbeStopped("an order did not cancel in time")

    def held(self) -> Decimal:
        try:
            return Decimal(self.trading.get_open_position(self.symbol).qty)
        except APIError as exc:
            if exc.status_code == 404:
                return Decimal(0)
            raise

    def last_price(self) -> Decimal:
        request = StockLatestTradeRequest(symbol_or_symbols=self.symbol, feed=DataFeed.IEX)
        trade = self.data.get_stock_latest_trade(request)[self.symbol]
        if datetime.now(UTC) - trade.timestamp > timedelta(minutes=5):
            raise ProbeStopped("latest IEX trade is over 5 minutes old; try a busier symbol")
        return Decimal(str(trade.price))

    # --- experiment --------------------------------------------------------
    def check_symbol(self) -> None:
        asset = self.trading.get_asset(self.symbol)
        self.say(f"{self.symbol}: tradable={asset.tradable} fractionable={asset.fractionable}")
        if not (asset.tradable and asset.fractionable):
            raise ProbeStopped("choose a tradable, fractionable symbol")
        orders = self.trading.get_orders(
            GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[self.symbol])
        )
        if self.held() != 0 or orders:
            raise ProbeStopped(f"the account already has a position or order in {self.symbol}")

    def run(self) -> None:
        clock = self.trading.get_clock()
        if not clock.is_open or clock.next_close - clock.timestamp < timedelta(minutes=15):
            raise ProbeStopped("run this during market hours, at least 15 minutes before the close")
        try:
            self.experiment()
        finally:
            try:
                self.clean_up()
            except Exception:
                self.say(f"  ACTION NEEDED: cleanup failed. {self.symbol} may still be held; "
                         "check the paper dashboard and close it there.")
                raise

    def experiment(self) -> None:
        price = self.last_price()
        qty = (BUDGET / price).quantize(Decimal("0.000001"), ROUND_DOWN)
        self.say(f"\n1. Fractional limit BUY of {qty} (about ${qty * price:.2f})")
        limit = (price * Decimal("1.005")).quantize(CENT)
        buy = self.submit(LimitOrderRequest, qty, OrderSide.BUY, limit_price=limit)
        buy = self.settle(buy, 60, FINISHED)
        self.say(f"  status {buy.status.value}, filled {buy.filled_qty} @ {buy.filled_avg_price}")
        self.say(f"  quantity echoed exactly: {Decimal(str(buy.qty)) == qty}")
        if buy.status.value != "filled":
            raise ProbeStopped("the buy did not fill completely")

        started, seen = time.monotonic(), Decimal(0)
        while seen != Decimal(str(buy.filled_qty)) and time.monotonic() - started < 60:
            rows = self.trading.get("/account/activities/FILL", {"after": buy.created_at.isoformat()})
            seen = sum((Decimal(r["qty"]) for r in rows if r["order_id"] == str(buy.id)), Decimal(0))
            time.sleep(self.wait)
        self.say(f"  fill records add up to the order: {seen == Decimal(str(buy.filled_qty))} "
                 f"after {time.monotonic() - started:.1f}s")

        self.say("\n2. Reusing the same client order ID")
        used = self.client_ids[-1]
        duplicate = self.attempt("duplicate buy", lambda: self.trading.submit_order(
            LimitOrderRequest(symbol=self.symbol, qty=float(qty), side=OrderSide.BUY,
                              time_in_force=TimeInForce.DAY, client_order_id=used,
                              limit_price=float(limit))))
        if duplicate is not None:
            raise ProbeStopped("a duplicate client order ID was accepted")

        qty = self.held()
        self.say(f"\n3. Protective stop for all {qty} shares, 10% below the price")
        low = (price * Decimal("0.90")).quantize(CENT)
        stop = self.attempt("fractional STOP, day", lambda: self.submit(
            StopOrderRequest, qty, OrderSide.SELL, stop_price=low))
        if stop is not None:
            echoed = Decimal(str(stop.qty)) == qty and Decimal(str(stop.stop_price)) == low
            self.say(f"            values echoed exactly: {echoed}; expires at {stop.expires_at}")

            self.say("\n4. A second sell while that stop is open")
            second = self.attempt("market SELL", lambda: self.submit(
                MarketOrderRequest, qty, OrderSide.SELL))
            if second is not None:
                raise ProbeStopped("Alpaca did NOT reserve the shares; duplicate sells are possible")

            self.say("\n5. Moving the stop up without cancelling it")
            higher = (price * Decimal("0.91")).quantize(CENT)
            moved = self.attempt("replace stop price", lambda: self.trading.replace_order_by_id(
                stop.id, ReplaceOrderRequest(stop_price=float(higher),
                                             client_order_id=self.new_id())))
            if moved is not None:
                stop = moved
                self.say(f"            new stop price {stop.stop_price}, quantity {stop.qty}")

            self.say("\n6. Cancelling the stop")
            self.must_cancel(stop)

        self.say("\n7. Other protective orders")
        for label, kind, tif, prices in (
            ("fractional STOP_LIMIT, day", StopLimitOrderRequest, TimeInForce.DAY,
             {"stop_price": low, "limit_price": low - CENT}),
            ("fractional STOP, good-til-cancelled", StopOrderRequest, TimeInForce.GTC,
             {"stop_price": low}),
        ):
            self.must_cancel(self.attempt(label, lambda k=kind, t=tif, p=prices: self.submit(
                k, qty, OrderSide.SELL, t, **p)))

        self.say("\n8. Does a stop really trigger? (one cent below the price, up to 3 minutes)")
        near = self.last_price().quantize(CENT, ROUND_DOWN) - CENT
        trigger = self.attempt(f"STOP at {near}", lambda: self.submit(
            StopOrderRequest, qty, OrderSide.SELL, stop_price=near))
        if trigger is not None:
            trigger = self.settle(trigger, 180, FINISHED)
            self.say(f"  status {trigger.status.value}, sold {trigger.filled_qty} "
                     f"@ {trigger.filled_avg_price}")
            if trigger.status.value not in FINISHED:
                self.say("  INCONCLUSIVE: the price did not fall far enough. Run again to retest.")

    def clean_up(self) -> None:
        self.say("\nCleanup")
        clean = True
        for client_id in self.client_ids:
            try:
                order = self.trading.get_order_by_client_id(client_id)
                if order.status.value not in FINISHED:
                    clean = self.cancel(order) and clean
            except APIError as exc:
                if exc.status_code != 404:  # 404: Alpaca never received it
                    clean = False
                    self.say(f"  could not check {client_id}: {exc}")
            except Exception as exc:  # keep going: later orders still need cancelling
                clean = False
                self.say(f"  could not check {client_id}: {type(exc).__name__}")
        # The symbol was empty at the start, so anything held now came from this run.
        remaining = self.held()
        if remaining > 0 and clean:
            sale = self.submit(MarketOrderRequest, remaining, OrderSide.SELL)
            self.settle(sale, 60, FINISHED)
            remaining = self.held()
        if clean and remaining == 0:
            self.say("  All probe orders are finished and nothing is held.")
        else:
            self.say(f"  ACTION NEEDED: {remaining} {self.symbol} may remain. "
                     "Check the paper dashboard and close it there.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Probe Alpaca paper trading.")
    parser.add_argument("--symbol", type=str.upper, help="stock or ETF to test with")
    parser.add_argument("--place-orders", action="store_true", help="place paper orders")
    args = parser.parse_args()
    if args.place_orders and not args.symbol:
        parser.error("--place-orders needs --symbol")
    try:
        trading, data = connect()
        account, clock = trading.get_account(), trading.get_clock()
        print(f"Connected to {PAPER_ENDPOINT}")
        print(f"Account status: {account.status.value}, trading blocked: {account.trading_blocked}")
        print(f"Open positions: {len(trading.get_all_positions())}")
        print(f"Market open now: {clock.is_open}. Next open: {clock.next_open:%Y-%m-%d %H:%M %Z}")
        if not args.symbol:
            return 0
        probe = Probe(trading, data, args.symbol)
        probe.check_symbol()
        if args.place_orders:
            try:
                probe.run()
            finally:
                REPORT.write_text("\n".join(probe.lines) + "\n", encoding="utf-8")
                print(f"\nSaved to {Path(REPORT).relative_to(PROJECT_ROOT)}")
        return 0
    except ProbeStopped as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1
    except APIError as exc:
        hint = " (are these PAPER keys?)" if exc.status_code in (401, 403) else ""
        print(f"Alpaca refused: HTTP {exc.status_code} {exc}{hint}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
