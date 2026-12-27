import pytest
import yaml

from trading_bot.config import DEFAULT_CONFIG, PAPER_ENDPOINT, ConfigError, parse_settings


@pytest.mark.parametrize(
    ("section", "key", "value"),
    [
        (None, "mode", "live"),
        (None, "mode", "paper"),  # with an empty paper watchlist
        ("paper", "poll_seconds", 0),
        ("risk", "flatten_minutes_before_close", 20),
        (None, "surprise", 1),
        (None, "watchlist", []),
        (None, "watchlist", ["A", "A"]),
        ("broker", "endpoint", "https://api.alpaca.markets"),
        ("broker", "endpoint", PAPER_ENDPOINT + ".evil.example"),
        ("risk", "max_position", "180"),
        ("risk", "daily_loss_limit", "0"),
        ("risk", "daily_loss_limit", "NaN"),
        ("risk", "max_open_positions", "3"),
        ("strategy", "stop_loss_pct", "2"),
    ],
)
def test_unsafe_settings_are_refused(section, key, value):
    raw = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    (raw[section] if section else raw)[key] = value
    with pytest.raises(ConfigError):
        parse_settings(raw)

