"""The rules of the experiment, fixed before any result was seen.

Changing these after looking at results would make the results meaningless.
"""

from datetime import date
from decimal import Decimal

PERIODS = {
    "develop": (date(2016, 1, 4), date(2021, 12, 31)),  # explore and adjust settings here
    "validate": (date(2022, 1, 1), date(2024, 12, 31)),  # check that changes hold up
    "final": (date(2025, 1, 1), date(2026, 12, 24)),  # one attempt only
}

GROUPS = {
    # The paper watchlist. Biased: chosen in December 2026, partly because these
    # moved a lot that month, and NVDA, TSLA and AMD are known past winners.
    "watchlist": ("SPY", "QQQ", "NVDA", "TSLA", "AMD"),
    # Chosen by rule: the nine original SPDR sector funds, all trading since 1998.
    "sectors": ("XLB", "XLE", "XLF", "XLI", "XLK", "XLP", "XLU", "XLV", "XLY"),
}
BENCHMARK = "SPY"

SLIPPAGE_BPS = {"base": Decimal(5), "harsh": Decimal(15)}  # per side
# SEC and FINRA fees on a $50 sale are far below a cent each. This assumes each
# one is rounded up to a whole cent, which is the unfavorable case.
FEES_PER_SALE = Decimal("0.02")

MIN_TRADES = 100
RANDOM_PERCENTILE = 95  # must beat this share of equally sized random entry sets
RANDOM_SETS = 2000
RANDOM_POOL_PER_SYMBOL = 4000

# --- Second experiment: monthly sector rotation -------------------------------
# Written on 2026-12-28, after dip-and-recovery failed and before this idea was
# run on any data. The settings are the conventional ones from published trend
# and momentum research, not the result of a search. One idea, one attempt.
ROTATION_GROUP = "sectors"
ROTATION_LOOKBACK = 252  # sessions, about 12 months
ROTATION_AVERAGE = 200  # sessions
ROTATION_HOLD = 3
# Shown to see whether the result is fragile. NOT for choosing a better setting.
ROTATION_NEIGHBORS = ((126, 200, 3), (189, 200, 3), (252, 150, 3), (252, 200, 2), (252, 200, 4))
# Pass marks: makes money after harsh costs; more return per unit of risk and a
# smaller worst drawdown than holding all nine sectors with the same money at
# work; beats RANDOM_PERCENTILE % of random monthly picks. The 100-trade minimum
# does not apply to a monthly strategy, so a pass here is weak evidence only.

# --- Rotation on earlier years ------------------------------------------------
# Written on 2026-12-28, after rotation failed one mark on 2016-2021 and before
# any earlier prices were downloaded. Same rule, costs and pass marks, one run.
# Passing every mark leads to `validate`; failing any drops the idea.
# Trend rules became popular partly because they worked in these years, so a
# pass is weaker evidence than a fail.
EARLIER = (date(1998, 12, 22), date(2015, 12, 31))  # the funds' first day onwards
# The data must first agree with Alpaca's over 2016-2021, for every symbol: at
# most DATA_DAYS_OFF of days may differ by more than DATA_DAY_TOLERANCE.
DATA_DAY_TOLERANCE = 0.002
DATA_DAYS_OFF = 0.02
DATA_GROWTH_TOLERANCE = 0.01
# Outcome of that check: FAILED, mostly because Alpaca's data lacks some payouts
# (XLF 2016-09-19, most funds 2016-03-18). XLB and XLP opens missed the limit
# slightly. The user accepted Tiingo's prices anyway, before the 1999-2015 run.
