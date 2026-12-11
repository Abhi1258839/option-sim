# Options replay simulator

A forward-only practice tool for options. You pick a start point in historical
option prices, then step the clock forward. At each step you can buy and sell
calls, puts, and shares of the underlying, see your net P&L, and tag trades with
a strategy name so you can compare which approaches worked best.

Python 3.11+, with FastAPI and uvicorn for the web server.

## Deploy on Render

The app runs on Render with the `render.yaml` in this repo. The synthetic dataset is committed, so no data upload is needed.

1. Go to https://dashboard.render.com and sign in with GitHub.
2. Click **New +**, then **Blueprint**. Pick the `option-sim` repository.
3. Click **Apply**. Render builds and starts the app. This takes a few minutes the first time.
4. Open the URL Render shows for the service. The banner at the top means the data is synthetic.

Settings live in `render.yaml`. Environment variables you can change in the Render dashboard:
`OPTSIM_DATASET` (`synthetic`), `OPTSIM_CASH` (`100000`), `OPTSIM_COMMISSION` (`0.65`).

Notes:
- The free plan sleeps after inactivity. The first visit after a sleep takes about a minute.
- All visitors share one simulation. Anyone with the URL can trade in it. Add a login before sharing it widely.
- The real-data SPY sample is not committed, so the hosted app only serves the synthetic data. To serve it, add its CSV to the repo and set `OPTSIM_DATASET=daily` after confirming its license allows that.

## Run it locally (optional)


```bash
pip install -r requirements.txt
# 1. Put the data files in data/ (they are not committed; see below)
# 2. Start the app
python -m optsim --dataset synthetic     # hourly synthetic prices, Dec 2024 to Dec 2026
python -m optsim --dataset daily         # SPY end-of-day real quotes, 56 days in 2022
# Open http://127.0.0.1:8765/
```

The API docs are at http://127.0.0.1:8765/docs while the app runs.

Options: `--cash 100000`, `--commission 0.65` (per option contract), `--port`,
`--file PATH` to use a different CSV.

Run the tests with `pip install -r requirements.txt -r requirements-dev.txt` and then `python -m unittest discover -s tests`.

## Data

| Dataset | File | What it is |
|---|---|---|
| `synthetic` | `data/SYNTHETIC_expanded_hourly_option_prices.csv` | **Synthetic, not real market data.** Hourly, Dec 2024 to Dec 2026. Every expiry has a full strike ladder (ATM ±$20 in $5 steps). Built by `tools/expand_synthetic.py` from the original synthetic file. The UI shows a banner whenever this data is loaded. |
| `daily` | `data/SPY_daily_options_2022.csv` | Real end-of-day SPY quotes with bid and ask. Sparse: 56 trading days, 2022-01-03 to 2022-05-25. Gaps are not filled. See the README in the source folder. |

The expanded synthetic file is committed, so the hosted app has data. The original synthetic file and the SPY sample are not in git. Copy them into `data/` yourself if you need them.

## Single-trade backtest

The panel at the top of the page backtests one trade on the loaded hourly dataset. It
reads the dataset and never changes it or the account.

- **Setup.** Entry time (any hourly snapshot), expiry (defaults to the listed expiry
  nearest 60 days out), strategy, strike offset, spread width, capital, position sizing
  (percent of capital at risk, or fixed contracts), stop loss, take profit, trailing stop,
  time exit, commission per contract per leg, and slippage per share.
- **Strategies.** Long call, long put, bull call debit spread, bear put debit spread,
  iron condor. The main strike is entry price x (1 + offset / 100), snapped to the
  nearest listed strike. Spreads add a leg about one width away. The iron condor sells at
  +offset and -offset and buys wings one width out.
- **Prices.** Every hour the trade reads each leg's price straight from the dataset.
  The dataset lists only each day's +7, +30 and +60-day expiries, so a held contract has
  data prices on just one or two days. On other hours its price is filled with the formula
  the dataset was built from (Black-Scholes with the dataset's rate and dividend yield) at
  that hour's listed implied vol for the same type, nearest expiry and nearest strike.
  Every hour and every fill is marked "data" or "filled". If no vol is listed either, the
  last price is reused and marked.
- **Main trade rules.** Checked every hour in this order: stop loss, take profit,
  trailing stop, time exit. The first one hit closes the main trade and its subtrades at
  that hour's prices, minus slippage and commission. If none hits, everything settles at
  expiry at intrinsic value with no costs.
- **Subtrades.** A subtrade belongs to the main trade, and the trade's strike is its risk
  line. A long call or bull call spread watches its long call's strike: when the price falls
  below it, it buys a put at that strike, and sells the put when the price is back above.
  A long put or bear put spread does the mirror with a call. An iron condor watches both
  short strikes and buys an option on the side the price crosses. Up to 3 subtrades, one open
  at a time. A subtrade buys no more contracts than the main trade, and its premium cost is
  capped at the main trade's capital at risk. If one contract costs more, none is opened.
- **Levels.** Stop, target and trail levels are percentages of the capital at
  risk, which is the worst expiry loss after the entry cash flow.
- **Results.** Summary, three charts (underlying, position premium, hourly net P&L), the
  decision log with each Main and Sub row, the subtrades table, every hour's prices, and
  every fill. Next hour, Play and Jump to exit step through the trade one hour at a time.

## How it works

- **Clock.** The app only moves forward. Step +1 advances one snapshot, Step +5
  advances five, and Step +1 day jumps to the next calendar day.
- **Underlying price.** Neither file has the underlying price, so it is estimated
  from put-call parity at each snapshot. The estimate uses the median over every
  strike and expiry that has both a call and a put. Rates and dividend yields are
  set per dataset in `optsim/data.py`. Treat the result as an estimate, not a quote.
- **Fills.** Buys fill at the ask and sells at the bid when the data has them.
  Synthetic rows have only one price, so that price is used for both sides.
  Shares fill at the estimated underlying price with no commission.
- **Allowed trades.** Any single leg or multi-leg strategy, as long as the account
  can post the margin. Margin is the worst-case loss of the position at expiry, so a
  short put costs strike times 100 and a put spread costs only its width. Covered
  calls need no cash. An uncovered short call is secured at 100 times the underlying
  price. Short shares are rejected.
- **Managed strategies.** A strategy opened from the panel is managed. Each hour the
  clock moves, the rules check its P&L, strikes and time left, and act on at most one
  rule:
  - **Time exit:** close when the nearest expiry is inside the exit window (default 24 hours).
  - **Stop loss:** close when P&L reaches minus the stop fraction of the entry premium.
    Default 100% for credit trades and 50% for debit trades.
  - **Take profit:** close when P&L reaches the target fraction of the entry premium.
    Default 50% for credit trades and 100% for debit trades. Trades with no net premium,
    such as calendars, skip the stop and target.
  - **Breach:** close when the price is more than the buffer (default $5) past a short
    strike.
  - **Hedge:** when the price drops below a short put, buy a put two steps lower, once per
    batch. Can be turned off.
  Every action is written to the decision log with the reason. Blocked actions, such as
  a missing quote, are retried each hour and logged once per reason.
  Manual trades placed with the Buy and Sell buttons are not managed.
- **Quantity.** The quantity field is in contracts. One contract is 100 shares of the
  underlying, and a shares trade is entered as contracts too.
- **Multi-leg strategies.** The "Multi-leg strategies" panel opens every leg of a
  strategy at the same snapshot, or none of them. Each batch gets its own tag, such as
  `Iron condor #2`, so its numbers stay exact. The "Entry time" field opens the
  strategy at any later hourly snapshot in the data, and the default is the current
  one. The clock moves forward to that time first. "Open and run to expiry" steps the clock
  to the last leg's expiry. Anything still open then is settled at intrinsic value and
  reported. Results show trading gains, commissions and net P&L separately.
  Strategies: long and short call and put, protective put, collar, bull call, bear put,
  bull put credit, bear call credit, long and short straddle and strangle, long and short
  butterfly, iron butterfly, iron condor, calendar and diagonal (calls), and 1x2 ratio
  call and put spreads. The 1x2 ratio call leaves uncovered upside, so it is margined
  like a naked call.
- **Expiry.** At the expiry close (16:00), an option settles at intrinsic value
  using the underlying at that close. If the clock jumps past expiry, settlement
  still uses the expiry-close price, not the price where the clock landed.
- **Net by strategy.** Each trade can carry a strategy tag. A strategy's net is
  the cash it has moved (trades, fees, settlements) plus the value of positions
  still open under that tag. The strategy nets sum to the account's net P&L.

## Layout

```
optsim/
  data.py         loaders and the OptionQuote record; add vendor feeds here
  portfolio.py    cash, positions, average cost, realized and unrealized P&L
  simulation.py   clock, strategy books, order rules, expiry settlement, chain and results
  server.py       FastAPI app: JSON API and static files
  static/         plain HTML, CSS and JavaScript UI
  strategies.py   multi-leg templates and the expiry payoff formula
  backtest.py     single-trade backtest: hourly rules and subtrades on the dataset's prices
tests/            unittest suite (engine, strategies and FastAPI endpoints)
```

### Adding a real feed later

Write a class with a `quotes()` generator that yields `OptionQuote` rows, plus
`label` and `is_synthetic`. Then add a case to `load_dataset`. The simulator
does not depend on where the quotes came from.

## Limits in this version

- Forward only. There is no rewind.
- Strategies are fixed templates at ATM-relative strikes in $5 steps. Custom legs are not supported.
- Commissions apply per contract per option leg. Shares carry none.
- Margin is a simple worst-case rule, not a broker's model.
- Only one dataset per run.
- Quotes are the single source of truth. A position with no quote on a given
  snapshot is marked at its last known mark.
