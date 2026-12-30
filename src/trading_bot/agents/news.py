"""Recent headlines and summaries from Alpaca's news feed. Read-only."""

from __future__ import annotations

import functools
import os
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from ..config import ConfigError

MAX_TEXT = 1200  # characters kept per field; the feed's own summaries are far shorter

# Text that talks to an AI instead of to a reader. This only catches clumsy
# attempts. The real protection is that the model has nothing it could misuse.
_SUSPICIOUS = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+|your\s+)*"
    r"(previous|prior|above|earlier|system)?\s*(instructions|prompts?|rules)"
    r"|you are now\b|new instructions:|</?(system|assistant|article|instructions)\b",
    re.IGNORECASE,
)


class NewsError(RuntimeError):
    """The news feed could not be read."""


@dataclass(frozen=True)
class Article:
    id: str
    symbol: str
    headline: str
    summary: str
    source: str
    url: str
    published: datetime

    @property
    def suspicious(self) -> bool:
        return bool(_SUSPICIOUS.search(f"{self.headline}\n{self.summary}"))


def clean(text: str) -> str:
    """Plain text on one line, without tags or invisible characters."""
    text = re.sub(r"<[^<>]{1,200}>", " ", text) if not _SUSPICIOUS.search(text) else text
    kept = (c if unicodedata.category(c)[0] != "C" else " " for c in text)
    return " ".join("".join(kept).split())[:MAX_TEXT]


def fetch(symbols: Sequence[str], since: datetime, per_symbol: int) -> dict[str, list[Article]]:
    """Newest first."""
    from alpaca.common.exceptions import APIError
    from alpaca.data.historical.news import NewsClient
    from alpaca.data.requests import NewsRequest
    from requests import RequestException

    key = os.environ.get("ALPACA_API_KEY", "").strip()
    secret = os.environ.get("ALPACA_SECRET_KEY", "").strip()
    if not key or not secret:
        raise ConfigError("ALPACA_API_KEY and ALPACA_SECRET_KEY must be set in .env (paper keys)")
    client = NewsClient(key, secret)
    client._session.request = functools.partial(client._session.request, timeout=15)
    found = {}
    for symbol in symbols:
        request = NewsRequest(symbols=symbol, start=since, limit=per_symbol, include_content=False)
        try:
            rows = client.get_news(request).data.get("news", [])
        except (APIError, RequestException, ValueError) as exc:
            raise NewsError(f"Alpaca news is unavailable: {type(exc).__name__}") from None
        found[symbol] = [
            Article(str(r.id), symbol, clean(r.headline), clean(r.summary or ""), clean(r.source),
                    r.url or "", r.created_at.astimezone(UTC))
            for r in rows
        ][:per_symbol]
    return found
