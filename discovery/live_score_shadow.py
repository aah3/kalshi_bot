"""
discovery/live_score_shadow.py

Win chance from the live basketball score, and practice trades against Kalshi's
prices. Pure functions, no network and no orders. ``tools/live_score_shadow.py``
records the data and prints the report.

Prices and chances are 0 to 1. Times are Unix seconds.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

TAKER_FEE_RATE = 0.07
MIN_EDGE = 0.07         # chance minus ask minus fee
MAX_SPREAD = 0.04
MIN_SECONDS_LEFT = 60
MAX_FEED_AGE = 120      # no new play for this long: a break, or a stuck feed
MAX_CYCLE_GAP = 15      # a longer hole in the recording means the state is old


@dataclass(frozen=True)
class League:
    name: str
    periods: int
    period_seconds: int
    # Logistic weights fitted on 2,555 games before 2026-08-01, in the order
    # used by win_chance().
    weights: tuple[float, float, float, float]


LEAGUES = {
    "KXNBAGAME": League("NBA", 4, 720, (0.0944, 0.8141, -0.0220, 0.1844)),
    "KXNCAAMBGAME": League("Men's college", 2, 1200, (0.1230, 0.5026, -0.0115, 0.5244)),
    "KXNCAAWBGAME": League("Women's college", 4, 600, (0.1012, 0.7616, 0.0390, 0.1112)),
    "KXWNBAGAME": League("WNBA", 4, 600, (0.1042, 0.5791, -0.0109, 0.2686)),
}


def best_prices(book: dict[str, Any]) -> list[float]:
    """[bid, ask, contracts at the ask] for YES. An empty side gives a bid of 0 or an ask of 1.

    Kalshi lists bids only. Buying YES means taking the best NO bid.
    """
    yes = max((float(p) for p, _ in book.get("yes_dollars") or []), default=0.0)
    no, size = max(((float(p), float(n)) for p, n in book.get("no_dollars") or []), default=(0.0, 0.0))
    return [yes, round(1 - no, 4), size]


def series_of(ticker: str) -> str:
    return ticker.split("-", 1)[0]


def split_teams(event_ticker: str, market_tickers: Iterable[str]) -> tuple[str, str] | None:
    """(away market, home market), read from an event such as KXNBAGAME-26DEC25SASNYK.

    Some series put the start time after the date, as in 26DEC251200SASNYK.
    """
    teams = event_ticker.rsplit("-", 1)[-1][7:].lstrip("0123456789")
    codes = {t.rsplit("-", 1)[-1]: t for t in market_tickers}
    for away in codes:
        for home in codes:
            if away != home and away + home == teams:
                return codes[away], codes[home]
    return None


def clock_seconds(clock: str) -> float | None:
    """'6:57' or '23.4' to seconds."""
    try:
        minutes, _, seconds = clock.strip().rpartition(":")
        return (int(minutes) if minutes else 0) * 60 + float(seconds)
    except (ValueError, AttributeError):
        return None


def seconds_left(league: League, period: int, clock: str) -> float | None:
    """Game time left. In overtime, the time left in that overtime."""
    in_period = clock_seconds(clock)
    if in_period is None or period < 1:
        return None
    return max(league.periods - period, 0) * league.period_seconds + in_period


def win_chance(league: League, lead: float, left: float, pregame: float) -> float:
    """Chance of winning, from our lead, the time left and our price at the start."""
    share = left / (league.periods * league.period_seconds)
    scale = math.sqrt(share + 0.004)
    p = min(max(pregame, 0.005), 0.995)
    strength = math.log(p / (1 - p))
    inputs = (lead / scale, strength * share / scale, lead, strength)
    z = sum(w * x for w, x in zip(league.weights, inputs))
    return 1 / (1 + math.exp(-min(max(z, -30), 30)))


def taker_fee(price: float) -> float:
    return TAKER_FEE_RATE * price * (1 - price)


@dataclass(frozen=True)
class Score:
    """The parts of Kalshi's live data we use."""

    away: int
    home: int
    period: int
    clock: str
    status: str
    scored_at: float | None     # when the last points were scored
    event_at: float | None      # when the last play happened
    delayed: bool               # Kalshi says the feed is running late

    @classmethod
    def from_details(cls, d: dict[str, Any]) -> "Score":
        return cls(
            away=int(d.get("away_points") or 0),
            home=int(d.get("home_points") or 0),
            period=int(d.get("period") or 0),
            clock=str(d.get("period_remaining_time") or ""),
            status=str(d.get("status") or ""),
            scored_at=d.get("score_last_updated_ts"),
            event_at=d.get("last_event_created_ts"),
            delayed=bool(d.get("live_data_delayed")),
        )

    @property
    def over(self) -> bool:
        return self.status == "closed"


@dataclass
class Game:
    event: str
    away: str       # market tickers
    home: str
    pregame: dict[str, float] = field(default_factory=dict)
    score: Score | None = None
    prices: dict[str, tuple[float, float]] = field(default_factory=dict)

    @property
    def league(self) -> League:
        return LEAGUES[series_of(self.event)]


@dataclass(frozen=True)
class Trade:
    event: str
    ticker: str
    at: float
    price: float
    chance: float
    filled: bool    # the price was still there on the next look


@dataclass(frozen=True)
class Reaction:
    """One change of score: how late we saw it and where the price was."""

    event: str
    delay: float
    before: float   # home price just before the points were scored
    seen: float     # when we saw the new score
    after: float    # a minute after we saw it


def chance_of(game: Game, ticker: str) -> float | None:
    s, pregame = game.score, game.pregame.get(ticker)
    if s is None or pregame is None:
        return None
    left = seconds_left(game.league, s.period, s.clock)
    if left is None:
        return None
    lead = s.home - s.away if ticker == game.home else s.away - s.home
    return win_chance(game.league, lead, left, pregame)


def signal(game: Game, ticker: str, now: float, min_edge: float = MIN_EDGE) -> float | None:
    """Our chance for this team when its price is cheap enough to buy, else None."""
    s, price = game.score, game.prices.get(ticker)
    if s is None or price is None or s.over or s.delayed or s.event_at is None:
        return None
    if now - s.event_at > MAX_FEED_AGE:
        return None
    left = seconds_left(game.league, s.period, s.clock)
    if left is None or left <= MIN_SECONDS_LEFT:
        return None
    bid, ask = price
    if not 0.03 < bid < ask < 0.97 or ask - bid > MAX_SPREAD + 1e-9:
        return None
    chance = chance_of(game, ticker)
    if chance is None or chance - ask - taker_fee(ask) < min_edge:
        return None
    return chance


def _mid(price: tuple[float, float] | None) -> float | None:
    if price is None or not 0 < price[0] < price[1] < 1:
        return None
    return (price[0] + price[1]) / 2


def _price_at(history: Sequence[tuple[float, float | None]], when: float) -> float | None:
    """The price in force at a time, or None if the recording had not started."""
    found = None
    for at, value in history:
        if at > when:
            break
        found = value
    return found


class Replay:
    """Runs a recording through the practice rules, in the order it happened."""

    def __init__(self, min_edge: float = MIN_EDGE) -> None:
        self.min_edge = min_edge
        self.games: dict[str, Game] = {}
        self.trades: list[Trade] = []
        self.last_at: float | None = None
        self._waiting: dict[tuple[str, str], tuple[float, float, float]] = {}
        self._done: set[tuple[str, str]] = set()
        self._history: dict[str, list[tuple[float, float | None]]] = defaultdict(list)
        self._changes: list[tuple[str, float, float]] = []

    def feed(self, line: dict[str, Any]) -> None:
        kind = line.get("k")
        if kind == "game":
            known = self.games.get(line["event"])
            if known is None:
                self.games[line["event"]] = Game(line["event"], line["away"], line["home"], dict(line.get("pregame") or {}))
            else:
                known.pregame.update(line.get("pregame") or {})
        elif kind == "look":
            self._look(line)

    def _look(self, line: dict[str, Any]) -> None:
        now = line["t"]
        fresh = self.last_at is not None and now - self.last_at <= MAX_CYCLE_GAP
        self.last_at = now
        if not fresh:
            # After a hole we do not know when anything changed.
            self._waiting.clear()
        for event, details in (line.get("s") or {}).items():
            game = self.games.get(event)
            if game is None:
                continue
            new, old = Score.from_details(details), game.score
            game.score = new
            scored = old is not None and new.away + new.home > old.away + old.home
            if fresh and scored and new.scored_at is not None:
                self._changes.append((event, new.scored_at, line.get("st", now)))
        for ticker, price in (line.get("p") or {}).items():
            game = self.games.get(ticker.rsplit("-", 1)[0])
            # Two numbers instead of three: recorded before this was fixed, from prices up to 15 s old.
            if game is None or len(price) < 3:
                continue
            bid, ask = price[:2]
            game.prices[ticker] = (bid, ask)
            self._history[ticker].append((now, _mid((bid, ask))))

        for key, (at, price, chance) in list(self._waiting.items()):
            del self._waiting[key]
            quote = self.games[key[0]].prices.get(key[1])
            filled = quote is not None and 0 < quote[1] <= price
            self.trades.append(Trade(key[0], key[1], at, price, chance, filled))
            if filled:
                self._done.add(key)

        for game in self.games.values():
            for ticker in (game.away, game.home):
                key = (game.event, ticker)
                if key in self._done or key in self._waiting:
                    continue
                chance = signal(game, ticker, now, self.min_edge)
                if chance is not None:
                    self._waiting[key] = (now, game.prices[ticker][1], chance)

    def reactions(self) -> list[Reaction]:
        found = []
        for event, scored_at, seen_at in self._changes:
            if self.last_at is None or self.last_at < seen_at + 60:
                continue
            history = self._history[self.games[event].home]
            prices = [_price_at(history, t) for t in (scored_at - 2, seen_at, seen_at + 60)]
            if None not in prices:
                found.append(Reaction(event, seen_at - scored_at, *prices))
        return found


def share_already_priced(reactions: Sequence[Reaction]) -> float | None:
    """How much of the price move had happened by the time we saw the score."""
    total = sum((r.after - r.before) ** 2 for r in reactions)
    if not total:
        return None
    return sum((r.seen - r.before) * (r.after - r.before) for r in reactions) / total


def profit(trade: Trade, payout: float) -> float:
    return payout - trade.price - taker_fee(trade.price)


def average_with_range(by_game: dict[str, list[float]]) -> tuple[float, float | None]:
    """Average and its 95% range, treating trades in one game as one bet."""
    n = sum(map(len, by_game.values()))
    mean = sum(map(sum, by_game.values())) / n
    k = len(by_game)
    if k < 10:
        return mean, None
    spread = sum((sum(v) - mean * len(v)) ** 2 for v in by_game.values()) * k / (k - 1)
    return mean, 1.96 * math.sqrt(spread) / n
