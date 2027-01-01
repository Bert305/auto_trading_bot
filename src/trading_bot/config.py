"""Load and strictly validate settings. Unknown or unsafe values stop startup."""

from __future__ import annotations

import types
from dataclasses import dataclass, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, get_type_hints

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "settings.yaml"
PAPER_ENDPOINT = "https://paper-api.alpaca.markets"


class ConfigError(ValueError):
    """Settings are missing, malformed or unsafe."""


def assert_paper_endpoint(url: str) -> None:
    """Exact match on purpose: no substring tricks, no alternative hosts."""
    if url != PAPER_ENDPOINT:
        raise ConfigError(f"Only the paper endpoint {PAPER_ENDPOINT} is allowed, got {url!r}")


@dataclass(frozen=True)
class BrokerConfig:
    endpoint: str
    mock_slippage_bps: Decimal


@dataclass(frozen=True)
class StrategyConfig:
    id: str
    bar_minutes: int
    lookback_bars: int
    dip_pct: Decimal
    recovery_pct: Decimal
    episode_expiry_bars: int
    ma_filter_bars: int
    stop_loss_pct: Decimal
    trailing_stop_pct: Decimal


@dataclass(frozen=True)
class RiskConfig:
    initial_allocation: Decimal
    max_position: Decimal
    max_open_positions: int
    min_cash_reserve: Decimal
    daily_loss_limit: Decimal
    max_entries_per_day: int
    no_entry_last_minutes: int
    max_bar_age_seconds: int
    entry_limit_buffer_pct: Decimal
    entry_order_ttl_minutes: int
    min_order_notional: Decimal
    settlement_days: int
    flatten_minutes_before_close: int


@dataclass(frozen=True)
class StorageConfig:
    backend: str
    sqlite_path: Path
    store_market_bars: bool
    kill_switch_path: Path


@dataclass(frozen=True)
class PaperConfig:
    watchlist: tuple[str, ...]
    poll_seconds: int
    bar_delay_seconds: int


@dataclass(frozen=True)
class DashboardConfig:
    monthly_service_cost: Decimal


@dataclass(frozen=True)
class ResearchConfig:
    provider: str
    model: str
    watchlist: tuple[str, ...]
    max_articles_per_symbol: int
    max_calls_per_day: int
    monthly_cost_limit: Decimal


@dataclass(frozen=True)
class Settings:
    mode: str
    broker: BrokerConfig
    watchlist: tuple[str, ...]
    strategy: StrategyConfig
    risk: RiskConfig
    storage: StorageConfig
    paper: PaperConfig
    dashboard: DashboardConfig
    research: ResearchConfig


def load_settings(path: Path = DEFAULT_CONFIG) -> Settings:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc
    return parse_settings(raw)


def parse_settings(raw: Any) -> Settings:
    settings = _build(Settings, raw, "settings")
    _validate(settings)
    return settings


def _build(cls: type, raw: Any, where: str) -> Any:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    names = {f.name for f in fields(cls)}
    if unknown := set(raw) - names:
        raise ConfigError(f"{where}: unknown keys {sorted(map(str, unknown))}")
    if missing := names - set(raw):
        raise ConfigError(f"{where}: missing keys {sorted(missing)}")
    hints = get_type_hints(cls)
    return cls(**{name: _convert(hints[name], raw[name], f"{where}.{name}") for name in names})


def _convert(kind: Any, value: Any, where: str) -> Any:
    if isinstance(kind, types.GenericAlias):  # tuple[str, ...]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{where} must be a list of strings")
        return tuple(value)
    if hasattr(kind, "__dataclass_fields__"):
        return _build(kind, value, where)
    if kind is Decimal:
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ConfigError(f"{where} must be a number")
        try:
            number = Decimal(str(value))
        except InvalidOperation as exc:
            raise ConfigError(f"{where} must be a number, got {value!r}") from exc
        if not number.is_finite():
            raise ConfigError(f"{where} must be finite")
        return number
    if kind is Path:
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{where} must be a path")
        return PROJECT_ROOT / value  # an absolute value replaces PROJECT_ROOT
    if type(value) is not kind:
        raise ConfigError(f"{where} must be {kind.__name__}, got {value!r}")
    return value


def _validate(s: Settings) -> None:
    def require(ok: bool, message: str) -> None:
        if not ok:
            raise ConfigError(message)

    require(
        s.mode in ("dry_run", "paper"),
        f"mode {s.mode!r} is not available: use 'dry_run' or 'paper' (there is no live trading)",
    )
    assert_paper_endpoint(s.broker.endpoint)
    require(0 <= s.broker.mock_slippage_bps < 1000, "mock_slippage_bps must be in [0, 1000)")

    require(bool(s.watchlist), "watchlist must not be empty")
    if s.mode == "paper":
        require(bool(s.paper.watchlist), "paper mode needs at least one symbol in paper.watchlist")
    for symbols in (s.watchlist, s.paper.watchlist, s.research.watchlist):
        require(len(set(symbols)) == len(symbols), "watchlist contains duplicates")
        require(all(w and w == w.strip().upper() for w in symbols), "symbols must be uppercase")
    # Each pass makes about 5 requests and Alpaca allows 200 per minute.
    require(3 <= s.paper.poll_seconds <= 30, "paper.poll_seconds must be between 3 and 30")
    require(0 <= s.paper.bar_delay_seconds <= 60, "paper.bar_delay_seconds must be 0 to 60")

    require(s.dashboard.monthly_service_cost >= 0, "monthly_service_cost must not be negative")
    ai = s.research
    require(ai.provider in ("none", "ollama", "anthropic"),
            "research.provider must be none, ollama or anthropic")
    require(ai.provider == "none" or bool(ai.model.strip()), "research.model must be set")
    require(1 <= ai.max_articles_per_symbol <= 20, "max_articles_per_symbol must be 1 to 20")
    require(1 <= ai.max_calls_per_day <= 100, "max_calls_per_day must be 1 to 100")
    require(0 <= ai.monthly_cost_limit <= 20, "monthly_cost_limit must be 0 to 20 dollars")
    require(s.storage.backend in ("supabase", "sqlite"), "storage.backend must be supabase or sqlite")

    st = s.strategy
    require(bool(st.id.strip()), "strategy.id must not be empty")
    require(st.bar_minutes > 0 and 390 % st.bar_minutes == 0, "bar_minutes must divide 390")
    require(st.lookback_bars >= 2, "lookback_bars must be at least 2")
    require(st.episode_expiry_bars >= 1, "episode_expiry_bars must be at least 1")
    require(st.ma_filter_bars >= 0, "ma_filter_bars must be 0 or more")
    for name in ("dip_pct", "recovery_pct", "stop_loss_pct", "trailing_stop_pct"):
        require(0 < getattr(st, name) < 1, f"{name} must be a fraction between 0 and 1")

    r = s.risk
    for name in (
        "initial_allocation", "max_position", "max_open_positions", "daily_loss_limit",
        "max_entries_per_day", "max_bar_age_seconds", "entry_order_ttl_minutes",
        "min_order_notional", "settlement_days",
    ):
        require(getattr(r, name) > 0, f"{name} must be positive")
    require(r.min_cash_reserve >= 0, "min_cash_reserve must not be negative")
    require(r.no_entry_last_minutes >= 0, "no_entry_last_minutes must not be negative")
    require(
        0 <= r.flatten_minutes_before_close <= r.no_entry_last_minutes,
        "flatten_minutes_before_close must not be longer than no_entry_last_minutes",
    )
    require(0 <= r.entry_limit_buffer_pct < Decimal("0.05"), "entry_limit_buffer_pct must be < 5%")
    require(
        r.max_position + r.min_cash_reserve <= r.initial_allocation,
        "max_position + min_cash_reserve must fit inside initial_allocation",
    )
