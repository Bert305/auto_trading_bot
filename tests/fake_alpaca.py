"""A tiny in-memory Alpaca paper server.

It replaces only the HTTP session inside the real SDK clients, so URLs, request
JSON and response parsing are exercised. It encodes our ASSUMPTIONS about
Alpaca; scripts/probe_alpaca.py checks the real thing.
"""

import json
import uuid
from datetime import UTC
from decimal import Decimal as D

import requests
from alpaca.trading.client import TradingClient

OPEN = ("new", "partially_filled", "pending_cancel")


class FakeAlpaca:
    def __init__(self, clock):
        self.clock = clock
        self.price = D(100)
        self.orders, self.activities, self.positions, self.sent = {}, [], {}, []
        self.asset = {"status": "active", "tradable": True, "fractionable": True}
        self.open = True
        self.slow_cancel = False  # leave orders in pending_cancel until settle_cancels()
        self.fill_fraction = D(1)
        self.reject_stops_later = False
        self.lose_next_reply = None  # "timeout" or 504, after processing the order
        self.client = TradingClient("key", "secret", paper=True, raw_data=True)
        self.client._retry = 0
        self.client._session.request = self.request

    def request(self, method, url, params=None, json=None, **_):
        assert url.startswith("https://paper-api.alpaca.markets/v2/")
        path = url.split("/v2/")[1]
        status, body = self.route(method, path, params or {}, json)
        if method == "POST" and self.lose_next_reply:
            lost, self.lose_next_reply = self.lose_next_reply, None
            if lost == "timeout":
                raise requests.ReadTimeout("lost")
            status, body = lost, {"code": 0, "message": "gateway timeout"}
        return self.reply(status, body)

    @staticmethod
    def reply(status, body):
        response = requests.Response()
        response.status_code = status
        response._content = b"" if body is None else json.dumps(body).encode()
        return response

    def route(self, method, path, params, body):
        if path == "clock":
            return 200, {"timestamp": self.now(), "is_open": self.open}
        if path == "account":
            return 200, {"status": "ACTIVE", "trading_blocked": False}
        if path.startswith("assets/"):
            return 200, self.asset
        if path == "positions":
            return 200, [{"symbol": s, "qty": str(q)} for s, q in self.positions.items() if q]
        if path == "account/activities/FILL":
            rows = [a for a in self.activities if a["transaction_time"] >= params["after"]]
            if token := params.get("page_token"):
                rows = rows[[a["id"] for a in rows].index(token) + 1 :]
            return 200, rows[: params["page_size"]]
        if path == "orders:by_client_order_id":
            found = [o for o in self.orders.values()
                     if o["client_order_id"] == params["client_order_id"]]
            return (200, found[0]) if found else (404, {"code": 1, "message": "not found"})
        if path == "orders" and method == "GET":
            return 200, [o for o in self.orders.values() if o["status"] in OPEN]
        if path == "orders":
            return self.place(body)
        if method == "DELETE":
            order = self.orders[path.split("/")[1]]
            if order["status"] not in OPEN:
                return 422, {"code": 1, "message": "not cancelable"}
            order["status"] = "pending_cancel" if self.slow_cancel else "canceled"
            return 204, None
        raise AssertionError(f"unexpected request {method} {path}")

    def now(self):
        return self.clock.now().astimezone(UTC).isoformat()

    def place(self, body):
        self.sent.append(body)
        if any(o["client_order_id"] == body["client_order_id"] for o in self.orders.values()):
            return 422, {"code": 1, "message": "client_order_id must be unique"}
        qty, selling = D(str(body["qty"])), body["side"] == "sell"
        same = [o for o in self.orders.values()
                if o["symbol"] == body["symbol"] and o["status"] in OPEN]
        if selling:
            held = sum((D(o["qty"]) - D(o["filled_qty"]) for o in same if o["side"] == "sell"), D(0))
            if qty > self.positions.get(body["symbol"], D(0)) - held:
                return 403, {"code": 1, "message": "insufficient qty available"}
        if any(o["side"] != body["side"] for o in same):
            return 403, {"code": 1, "message": "potential wash trade detected"}
        order = {**body, "id": str(uuid.uuid4()), "status": "new", "qty": str(qty),
                 "filled_qty": "0", "created_at": self.now()}
        self.orders[order["id"]] = order
        reply = dict(order)
        if body["type"] == "stop" and self.reject_stops_later:
            order["status"] = "rejected"
        elif body["type"] in ("market", "limit"):
            self.fill(order, qty if selling else (qty * self.fill_fraction).quantize(D("0.000001")))
        return 200, reply

    def fill(self, order, qty, price=None):
        filled = D(order["filled_qty"]) + qty
        order["filled_qty"] = str(filled)
        order["status"] = "filled" if filled == D(order["qty"]) else "partially_filled"
        sign = 1 if order["side"] == "buy" else -1
        held = self.positions.get(order["symbol"], D(0)) + sign * qty
        self.positions[order["symbol"]] = held
        self.activities.append({
            "id": f"act-{len(self.activities)}", "order_id": order["id"], "symbol": order["symbol"],
            "qty": str(qty), "price": str(price or self.price), "transaction_time": self.now()})

    def set_price(self, price):
        """Move the market and trigger any stop it reaches."""
        self.price = D(price)
        for order in self.orders.values():
            if order["type"] == "stop" and order["status"] in OPEN \
                    and self.price <= D(str(order["stop_price"])):
                self.fill(order, D(order["qty"]) - D(order["filled_qty"]))

    def settle_cancels(self):
        for order in self.orders.values():
            if order["status"] == "pending_cancel":
                order["status"] = "canceled"

    def expire_day_orders(self):
        for order in self.orders.values():
            if order["status"] in OPEN:
                order["status"] = "expired"

    def of(self, kind):
        return [o for o in self.orders.values() if o["type"] == kind]
