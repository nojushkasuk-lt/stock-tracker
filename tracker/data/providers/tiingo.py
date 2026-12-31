"""Transient Tiingo Starter snapshots for the watchlist aggregate and news lookups."""

import logging
import math
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

import httpx

from tracker import config

SNAPSHOT_URL = "https://api.tiingo.com/tiingo/equity/intraday"
# Every snapshot downloads all US stocks (about 2.4 MB) and Starter allows 1 GB a month: 15 minutes ran out by the 22nd.
REFRESH_SECONDS = 30 * 60
NEW_YORK = ZoneInfo("America/New_York")
# A quote older than this is not "moving now": weekends, market holidays, and the hours after 20:00 New York
# time when trading stops. The snapshot then still holds the last session's moves.
LIVE_WINDOW = timedelta(hours=1)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WatchlistChange:
    percent: float
    as_of: datetime
    covered: int


@dataclass(frozen=True)
class NotableMove:
    direction: str
    session: date
    previous_session: date


@dataclass(frozen=True)
class _Move:
    percent: float
    timestamp: datetime
    session: date
    previous_session: date


def _parse_move(row: dict) -> _Move | None:
    try:
        last = float(row["tngoLast"])
        close = float(row["prevClose"])
        timestamp = datetime.fromisoformat(row["timestamp"])
        previous = date.fromisoformat(row["prevDate"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if timestamp.tzinfo is None or not (0 < last < math.inf and 0 < close < math.inf):
        return None
    timestamp = timestamp.astimezone(NEW_YORK)
    # Tiingo rolls its previous-close baseline at 8 p.m. Eastern.
    session = (timestamp + timedelta(hours=4)).date()
    percent = (last / close - 1) * 100
    if previous >= session or not math.isfinite(percent):
        return None
    return _Move(percent, timestamp, session, previous)


def _fetch(token: str) -> dict[str, _Move]:
    try:
        url = httpx.URL(SNAPSHOT_URL)
        headers = {"Authorization": f"Token {token}"}
        for _ in range(3):
            response = httpx.get(str(url), headers=headers, timeout=8)
            if not response.has_redirect_location:
                break
            target = url.join(response.headers["Location"])
            if target.scheme != "https" or target.host != url.host or target.port != url.port:
                logger.warning("Tiingo snapshot redirected outside its API origin")
                return {}
            url = target
        response.raise_for_status()
        rows = response.json()
    except httpx.HTTPStatusError as exc:
        logger.warning("Tiingo snapshot returned HTTP %s", exc.response.status_code)
        return {}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.warning("Tiingo snapshot failed (%s)", type(exc).__name__)
        return {}
    if not isinstance(rows, list):
        return {}
    moves = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(ticker := row.get("ticker"), str):
            continue
        if move := _parse_move(row):
            moves[ticker.upper()] = move
    return moves


_lock = threading.Lock()
_cached_moves: dict[str, _Move] = {}
_refresh_at = 0.0


def _symbol(ticker: str) -> str:
    """Tiingo writes share classes with a dash (BRK-B), like our universe; never with a dot."""
    return ticker.upper().replace(".", "-")


def _snapshot(symbols: set[str]) -> dict[str, _Move]:
    token = config.TIINGO_API_KEY
    if not symbols or not token:
        return {}
    global _cached_moves, _refresh_at
    with _lock:
        if monotonic() >= _refresh_at:
            _cached_moves = _fetch(token)
            _refresh_at = monotonic() + REFRESH_SECONDS
        return {symbol: _cached_moves[symbol] for symbol in symbols if symbol in _cached_moves}


def _snapshot_moves(symbols: set[str]) -> list[_Move]:
    return list(_snapshot(symbols).values())


@dataclass(frozen=True)
class SharpMoves:
    """Qualitative view of one snapshot: which stocks are moving sharply and which way. No prices or percentages.
    `moves` holds live moves only; when trading has stopped, `live` is False and `as_of` is the last quote's time."""
    as_of: datetime | None
    session: date | None
    moves: dict[str, NotableMove]
    live: bool = True


def _now() -> datetime:
    return datetime.now(NEW_YORK)


def _is_live(timestamp: datetime) -> bool:
    return _now() - timestamp <= LIVE_WINDOW


def _current(moves: dict[str, _Move]) -> dict[str, _Move]:
    """Keep only quotes from the latest session in the snapshot (a stale symbol never counts as today's move)."""
    if not moves:
        return {}
    latest = max(move.session for move in moves.values())
    return {symbol: move for symbol, move in moves.items() if move.session == latest}


def sharp_moves(thresholds: dict[str, float]) -> SharpMoves:
    """Directions of stocks whose move since the previous close is at least their threshold (ticker -> percent)."""
    by_symbol = {_symbol(ticker): ticker for ticker in thresholds}
    current = _current(_snapshot(set(by_symbol)))
    as_of = max((m.timestamp for m in current.values()), default=None)
    live = as_of is not None and _is_live(as_of)
    moves = {}
    for symbol, move in current.items():
        ticker = by_symbol[symbol]
        if live and _is_live(move.timestamp) and abs(move.percent) >= thresholds[ticker]:
            moves[ticker] = NotableMove("rose" if move.percent > 0 else "fell", move.session, move.previous_session)
    return SharpMoves(as_of, next(iter(current.values())).session if current else None, moves, live)


def intraday_changes(tickers: list[str]) -> dict[str, tuple[float, datetime, date]]:
    """Internal trigger only (alerts job): percent change since the previous close, quote time and session.
    Never display, email or store these numbers (Tiingo Starter is internal use)."""
    by_symbol = {_symbol(ticker): ticker for ticker in tickers}
    return {by_symbol[symbol]: (move.percent, move.timestamp, move.session)
            for symbol, move in _current(_snapshot(set(by_symbol))).items()}


def notable_move(ticker: str) -> NotableMove | None:
    """Expose only the direction and session of a move that meets the coverage threshold."""
    moves = _snapshot_moves({_symbol(ticker)})
    if moves and _is_live(moves[0].timestamp) and abs(moves[0].percent) >= config.MOVE_THRESHOLD_PCT:
        move = moves[0]
        return NotableMove("rose" if move.percent > 0 else "fell", move.session, move.previous_session)
    return None


def watchlist_change(tickers: list[str]) -> WatchlistChange | None:
    """Return only the aggregate, and only for two or more comparable quotes."""
    symbols = {_symbol(ticker) for ticker in tickers}
    if len(symbols) < 2:
        return None
    moves = _snapshot_moves(symbols)
    groups: dict[tuple[date, date], list[_Move]] = {}
    for move in moves:
        groups.setdefault((move.session, move.previous_session), []).append(move)
    if not groups:
        return None
    latest = groups[max(groups)]
    if len(latest) < 2:
        return None
    return WatchlistChange(math.fsum(move.percent / len(latest) for move in latest),
                           min(move.timestamp for move in latest), len(latest))


def closing_changes(tickers: list[str], session: date) -> dict[str, float]:
    """Fetch official split-adjusted closes for an internal, transient news trigger."""
    changes = {}
    with httpx.Client(headers={"Authorization": f"Token {config.TIINGO_API_KEY}"}, timeout=8) as client:
        for ticker in dict.fromkeys(tickers):
            symbol = _symbol(ticker)
            response = client.get(
                f"https://api.tiingo.com/tiingo/daily/{symbol}/prices",
                params={"startDate": (session - timedelta(days=10)).isoformat(), "endDate": session.isoformat()},
            )
            if response.status_code in (400, 404):
                continue
            response.raise_for_status()
            try:
                closes = sorted((date.fromisoformat(row["date"][:10]), float(row["adjClose"]))
                                for row in response.json())
            except (KeyError, TypeError, ValueError):
                continue
            if len(closes) < 2 or closes[-1][0] != session or closes[-2][0] >= session:
                continue
            previous, latest = closes[-2][1], closes[-1][1]
            if 0 < previous < math.inf and 0 < latest < math.inf:
                change = (latest / previous - 1) * 100
                if math.isfinite(change):
                    changes[ticker] = change
    return changes
