from datetime import date

import pandas as pd
import pytest

from trading_bot.backtest import tiingo
from trading_bot.config import ConfigError


class FakeConnection:
    status, body, seen = 200, b"[]", []

    def __init__(self, host, timeout):
        assert host == "api.tiingo.com"

    def request(self, method, path, headers):
        self.seen.append((method, path, headers))

    def getresponse(self):
        return self

    def read(self):
        return self.body

    def close(self):
        pass


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(tiingo.http.client, "HTTPSConnection", FakeConnection)
    monkeypatch.setattr(FakeConnection, "seen", [])
    monkeypatch.setenv("TIINGO_API_TOKEN", "secret-token")
    return monkeypatch


def test_download_stops_before_unseen_years_and_hides_the_token(fake, tmp_path):
    row = {f: 1.5 for f in tiingo.FIELDS} | {"date": "1999-01-04T00:00:00.000Z"}
    fake.setattr(FakeConnection, "body", pd.Series([row]).to_json(orient="values").encode())
    tiingo.download(["XLK"], tmp_path)
    ((method, path, headers),) = FakeConnection.seen
    assert method == "GET" and "endDate=2021-12-31" in path and "secret" not in path
    assert headers["Authorization"] == "Token secret-token"
    loaded = tiingo.load(["XLK"], date(2015, 12, 31), tmp_path)
    assert loaded.dates == [date(1999, 1, 4)] and loaded.close["XLK"] == [1.5]


def test_failures_are_plain_and_do_not_show_the_token(fake, tmp_path):
    fake.setattr(FakeConnection, "status", 401)
    with pytest.raises(ConfigError, match="HTTP 401") as error:
        tiingo.download(["XLK"], tmp_path)
    assert "secret" not in str(error.value) and not list(tmp_path.iterdir())
    fake.delenv("TIINGO_API_TOKEN")
    with pytest.raises(ConfigError, match="missing"):
        tiingo.download(["XLK"], tmp_path)


def test_gaps_are_refused(tmp_path):
    for name, days in (("A", ["1999-01-04", "1999-01-05"]), ("B", ["1999-01-04"])):
        frame = pd.DataFrame({"date": days, **{f: 1.0 for f in tiingo.FIELDS}})
        frame.to_csv(tmp_path / f"{name}.csv.gz", index=False)
    with pytest.raises(ConfigError, match="gaps"):
        tiingo.load(["A", "B"], date(2015, 12, 31), tmp_path)
