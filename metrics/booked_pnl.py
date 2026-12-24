"""The query behind every daily loss limit, shared by the gate and the blotter."""

# P&L realised since a cutoff. Leg level, so a partly sold position counts at once
# and each part counts on the day it closed. Fees are already in both columns.
BOOKED_PNL_SQL = """
SELECT COALESCE(SUM(
    COALESCE(realised_pnl_cents, 0) + COALESCE(settlement_pnl_cents, 0)
), 0)
FROM trades
WHERE status != 'open' AND exit_time >= ?
"""
