"""
strategy/soccer_red_card.py — NO on a soccer tie after the underdog gets a red card

The rule, with no connection to Kalshi: this file cannot send an order.
tools/soccer_red_card.py runs it in practice mode.

Fixed on 2027-01-02, before any game it will be judged on. Do not change it while recording:
  1. Every soccer game with a Kalshi winner market. Only the first red card of the game counts,
     and only up to minute 80.
  2. The card goes to the underdog: the team with the lower price 2 minutes before kickoff.
  3. Wait 5 minutes after the card shows up. If it was taken back by then, do nothing.
  4. The middle price of the tie is then under 20c, with a spread of 5c or less.
  5. Buy NO on the tie at the ask, pay the fee, hold to the end.
"""

from __future__ import annotations

LAST_MINUTE = 80
WAIT = 5 * 60           # seconds from seeing the card to the bet
ODDS_BEFORE = 2 * 60    # seconds before kickoff at which the underdog is decided
MAX_TIE = 20            # cents
MAX_SPREAD = 5          # cents
MAX_START_SPREAD = 6    # cents, for the prices before kickoff

Quote = tuple[float, float]     # YES bid and ask, in cents


def underdog(home: Quote, away: Quote) -> str | None:
    """"home" or "away", or None without usable prices or with two equal teams."""
    for bid, ask in (home, away):
        if not 0 <= bid < ask <= 100 or round(ask - bid, 1) > MAX_START_SPREAD:
            return None
    if sum(home) == sum(away):
        return None
    return "home" if sum(home) < sum(away) else "away"


def no_price(tie: Quote) -> float | None:
    """What NO on the tie costs now, in cents, if the price fits the rule."""
    bid, ask = tie
    if not 1 <= bid < ask <= 99 or round(ask - bid, 1) > MAX_SPREAD or (bid + ask) / 2 >= MAX_TIE:
        return None
    return round(100 - bid, 1)
