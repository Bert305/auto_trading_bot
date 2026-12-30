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

# --- Third experiment: dips in an uptrend ---------------------------------------
# Written on 2026-12-30, before this rule was run on any data. Same strategy, exits
# and costs as the first experiment, but a symbol may only be bought on days after
# it closed above the average of its last UPTREND_AVERAGE closes. That length is the
# conventional one, not the result of a search. One run on `develop`, no adjusting.
# The first UPTREND_AVERAGE sessions only build the average.
UPTREND_GROUP = "watchlist"
UPTREND_AVERAGE = 200
# Pass marks: the same four, with random entries limited to the same uptrend days.
# The bar is higher because this is the third idea: more tries, more lucky passes.
UPTREND_PERCENTILE = 98
# Outcome: FAILED on `develop` (three of four marks), so the idea is dropped.

# --- Fourth experiment: machine learning entries ----------------------------------
# Written on 2026-12-30, before the model was run on any data. Every half hour the
# model estimates what buying now, with the bot's own exits, would return after base
# costs. It buys when that is above zero. It learns from all 14 symbols and trades the
# watchlist. At the start of every quarter it is retrained on all earlier days, then
# used on that quarter only, so it never sees the days it is judged on. One model,
# one set of settings, one run on `develop`, no adjusting.
LEARN_GROUP = "watchlist"
LEARN_FIRST_TRADE = date(2018, 1, 1)  # 2016-2017 are for learning only
LEARN_SETTINGS = {
    "max_iter": 200, "learning_rate": 0.05, "max_depth": 3, "min_samples_leaf": 500,
    "l2_regularization": 10.0, "early_stopping": False, "random_state": 0,
}
LEARN_POSITION = Decimal(50)
# Pass marks: MIN_TRADES trades, money after base and after harsh costs, and more per
# trade than this share of random entries in the same symbols and years. The bar is
# higher again because this is the fourth idea tried on these years.
LEARN_PERCENTILE = 99
# Outcome: FAILED on `develop`. It beat every random set but lost 0.02% per trade after
# base costs and 0.22% after harsh costs. Do not loosen the costs or retune because of it.

# --- Shadow mode: the same model on days that have not happened yet ----------------
# Written on 2026-12-30, before the first shadow day. Same model, settings, symbols and
# limits as the fourth experiment. It places no orders. Judged once, when it reaches
# SHADOW_TRADES trades: money after base and after harsh costs, and more per trade than
# RANDOM_PERCENTILE % of random entries. Before that, results are progress, not proof.
# If the model or its settings change, the count starts again from zero.
SHADOW_TRADES = 250
