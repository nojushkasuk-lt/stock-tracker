"""Tiingo snapshot parsing and the watchlist aggregate (transient, in memory)."""

import re
from datetime import date, datetime
from pathlib import Path

import pytest

from jobs import intraday_alerts
from tracker import config
from tracker.data.providers import tiingo


def _row(ticker, last, prev, ts="2026-11-25T10:30:00-05:00", prev_date="2026-11-24"):
    return {"ticker": ticker, "tngoLast": last, "prevClose": prev, "timestamp": ts, "prevDate": prev_date}


@pytest.fixture
def snapshot(monkeypatch):
    rows = []

    def fake_fetch(token):
        return {r["ticker"].upper(): m for r in rows if (m := tiingo._parse_move(r))}

    monkeypatch.setattr(config, "TIINGO_API_KEY", "test-token")
    monkeypatch.setattr(tiingo, "_fetch", fake_fetch)
    monkeypatch.setattr(tiingo, "_refresh_at", 0.0)
    monkeypatch.setattr(tiingo, "_now", lambda: datetime(2026, 11, 25, 10, 45, tzinfo=tiingo.NEW_YORK))
    return rows


def test_share_classes_match_tiingo_dash_symbols(snapshot):
    snapshot += [_row("BRK-B", 99.0, 100.0), _row("AAPL", 103.0, 100.0)]
    change = tiingo.watchlist_change(["BRK-B", "AAPL"])
    assert change is not None and change.covered == 2
    assert change.percent == pytest.approx(1.0)
    assert tiingo.watchlist_change(["BRK.B", "AAPL"]).covered == 2  # dotted input is normalised too


def test_aggregate_uses_only_the_latest_comparable_session(snapshot):
    snapshot += [_row("AAPL", 110.0, 100.0), _row("MSFT", 90.0, 100.0),
                 _row("OLD", 200.0, 100.0, ts="2026-11-20T15:00:00-05:00", prev_date="2026-11-19")]
    change = tiingo.watchlist_change(["AAPL", "MSFT", "OLD"])
    assert change.covered == 2 and change.percent == pytest.approx(0.0)


def test_single_stock_or_unconfigured_feed_gives_no_aggregate(snapshot, monkeypatch):
    snapshot += [_row("AAPL", 110.0, 100.0)]
    assert tiingo.watchlist_change(["AAPL"]) is None
    monkeypatch.setattr(config, "TIINGO_API_KEY", "")
    assert tiingo.watchlist_change(["AAPL", "MSFT"]) is None


def test_overnight_trading_counts_toward_the_next_session():
    # 8 p.m. Eastern rolls the baseline: an overnight print belongs to the next day's session.
    move = tiingo._parse_move(_row("NVDA", 147.44, 155.38, ts="2026-11-24T21:30:00-05:00"))
    assert move.session == date(2026, 11, 25) and move.previous_session == date(2026, 11, 24)
    assert tiingo._parse_move(_row("NVDA", 1.0, 0.0)) is None  # no division by a zero close


def test_notable_move_exposes_direction_and_session_only(snapshot):
    snapshot += [_row("NVDA", 94.0, 100.0)]
    move = tiingo.notable_move("NVDA")
    assert move == tiingo.NotableMove("fell", date(2026, 11, 25), date(2026, 11, 24))
    snapshot[:] = [_row("NVDA", 99.0, 100.0)]
    tiingo._refresh_at = 0.0
    assert tiingo.notable_move("NVDA") is None


def test_quotes_from_a_stopped_session_are_not_moving_now(snapshot, monkeypatch):
    # Thanksgiving morning: the snapshot still holds the previous evening's after-hours quotes.
    snapshot += [_row("VRTX", 90.0, 100.0, ts="2026-11-25T20:00:00-05:00")]
    monkeypatch.setattr(tiingo, "_now", lambda: datetime(2026, 11, 26, 10, 0, tzinfo=tiingo.NEW_YORK))
    snap = tiingo.sharp_moves({"VRTX": 5.0})
    assert snap.moves == {} and not snap.live and snap.as_of.hour == 20
    assert tiingo.notable_move("VRTX") is None
    monkeypatch.setattr(tiingo, "_now", lambda: datetime(2026, 11, 25, 20, 30, tzinfo=tiingo.NEW_YORK))
    assert tiingo.sharp_moves({"VRTX": 5.0}).moves["VRTX"].direction == "fell"  # still live half an hour later


def test_snapshot_schedule_fits_the_monthly_bandwidth():
    """Each snapshot holds every US stock (about 2.4 MB, December 2026); Tiingo Starter allows 1 GB a month."""
    script = (Path(__file__).parent.parent / "deploy" / "cloudrun.sh").read_text()
    step = int(re.search(r'--schedule "\*/(\d+) 9-16 \* \* 1-5"', script).group(1))
    runs = sum(intraday_alerts.market_hours(datetime(2026, 12, 1, hour, minute))
               for hour in range(9, 17) for minute in range(0, 60, step))
    assert runs * 23 * 2.4 <= 800  # MB in the longest month, leaving room for the website and closing news
    assert tiingo.REFRESH_SECONDS >= step * 60
