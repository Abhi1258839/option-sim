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

Run the tests with `pip install -r requirements-dev.txt` and then `python -m unittest discover -s tests`.

## Data

| Dataset | File | What it is |
|---|---|---|
| `synthetic` | `data/SYNTHETIC_expanded_hourly_option_prices.csv` | **Synthetic, not real market data.** Hourly, Dec 2024 to Dec 2026. Every expiry has a full strike ladder (ATM ±$20 in $5 steps). Built by `tools/expand_synthetic.py` from the original synthetic file. The UI shows a banner whenever this data is loaded. |
| `daily` | `data/SPY_daily_options_2022.csv` | Real end-of-day SPY quotes with bid and ask. Sparse: 56 trading days, 2022-01-03 to 2022-05-25. Gaps are not filled. See the README in the source folder. |

The expanded synthetic file is committed, so the hosted app has data. The original synthetic file and the SPY sample are not in git. Copy them into `data/` yourself if you need them.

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
- **Allowed trades.** Long calls and puts, short puts that are cash-secured (the
  cash must cover strike times 100 per put), and long shares.
  Naked short calls and short shares are rejected.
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
  simulation.py   clock, order rules, expiry settlement, chain and strategy views
  server.py       FastAPI app: JSON API and static files
  static/         plain HTML, CSS and JavaScript UI
tests/            unittest suite (engine and FastAPI endpoints)
```

### Adding a real feed later

Write a class with a `quotes()` generator that yields `OptionQuote` rows, plus
`label` and `is_synthetic`. Then add a case to `load_dataset`. The simulator
does not depend on where the quotes came from.

## Limits in this version

- Forward only. There is no rewind.
- Single-instrument orders only. A multi-leg strategy is several orders.
- No commissions on shares. No margin model beyond the cash-secured put rule.
- Only one dataset per run.
- Quotes are the single source of truth. A position with no quote on a given
  snapshot is marked at its last known mark.
