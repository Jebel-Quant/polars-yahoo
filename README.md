# polars-yahoo

[![PyPI version](https://badge.fury.io/py/polars-yahoo.svg)](https://pypi.org/project/polars-yahoo/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](https://github.com/jebel-quant/polars-yahoo/blob/main/LICENSE)
[![Python versions](https://img.shields.io/badge/Python-3.11%20•%203.12%20•%203.13%20•%203.14%20•%203.15-blue?logo=python)](https://www.python.org/)
[![CI](https://github.com/jebel-quant/polars-yahoo/actions/workflows/rhiza_ci.yml/badge.svg?event=push)](https://github.com/jebel-quant/polars-yahoo/actions/workflows/rhiza_ci.yml)
[![Coverage](https://jebel-quant.github.io/polars-yahoo/coverage-badge.svg)](https://jebel-quant.github.io/polars-yahoo/reports/html-coverage/)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg?logo=ruff)](https://github.com/astral-sh/ruff)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/jebel-quant/polars-yahoo/badge)](https://scorecard.dev/viewer/?uri=github.com/jebel-quant/polars-yahoo)
[![Rhiza](https://img.shields.io/badge/dynamic/yaml?url=https%3A%2F%2Fraw.githubusercontent.com%2Fjebel-quant%2Fpolars-yahoo%2Fmain%2F.rhiza%2Ftemplate.yml&query=%24.ref&label=rhiza)](https://github.com/jebel-quant/rhiza)
[![Downloads](https://static.pepy.tech/personalized-badge/polars-yahoo?period=month&units=international_system&left_color=black&right_color=orange&left_text=PyPI%20downloads%20per%20month)](https://pepy.tech/project/polars-yahoo)

Minimal Yahoo Finance price history, returned as [polars](https://pola.rs) DataFrames.
No pandas, two dependencies (`polars`, `curl_cffi`), and three things only:
OHLCV bars, dividends and splits.

Inspired by [yfinance](https://github.com/ranaroussi/yfinance); written from scratch.
Not affiliated with Yahoo — check Yahoo's terms of use before relying on the data.

## Install

```bash
uv add polars-yahoo
```

## Use

These calls go to Yahoo, so the README check skips this block (`+RHIZA_SKIP`).

```python +RHIZA_SKIP
import polars_yahoo as yh

# One symbol
yh.Ticker("AAPL").history(period="1y")  # daily bars
yh.Ticker("AAPL").history(start="2024-01-01", end="2024-07-01", interval="1wk")
yh.Ticker("SAP.DE").history(period="5d", interval="5m")  # intraday

# Several symbols, fetched concurrently, stacked into one long frame
yh.download(["AAPL", "MSFT", "SAP.DE"], period="6mo")

# Corporate actions (full history)
yh.Ticker("AAPL").dividends()
yh.Ticker("AAPL").splits()
```

## Output

Price frames are long-format, one row per ticker and bar:

| column | type | notes |
|---|---|---|
| `ticker` | `String` | |
| `date` | `Date` | daily and longer intervals; the exchange-local calendar date |
| `timestamp` | `Datetime(us, tz)` | intraday intervals instead of `date`; exchange time zone |
| `open`, `high`, `low`, `close` | `Float64` | as Yahoo reports them, unadjusted |
| `adj_close` | `Float64` | Yahoo's split- and dividend-adjusted close; null for intraday |
| `volume` | `Int64` | |

`download` converts intraday timestamps to UTC when the symbols trade in
different time zones, because a polars column holds one time zone.

To adjust OHLC yourself:

```python
import polars as pl

df = pl.DataFrame({"open": [10.0], "high": [12.0], "low": [9.0], "close": [11.0], "adj_close": [5.5]})
adjusted = df.with_columns(pl.col("open", "high", "low", "close") * pl.col("adj_close") / pl.col("close"))
print(adjusted.row(0))
```

```result
(5.0, 6.0, 4.5, 5.5, 5.5)
```

`dividends()` returns `ticker, date, dividend`; `splits()` returns
`ticker, date, numerator, denominator, ratio`.

## Arguments

- `period`: `1d 5d 1mo 3mo 6mo 1y 2y 5y 10y ytd max` (ignored when `start` is given)
  `max` is sent to Yahoo as a window starting 1900-01-01, because for `range=max` Yahoo
  returns monthly bars whatever the interval; it is rejected for intraday intervals.
- `interval`: `1m 2m 5m 15m 60m 90m 1h 1d 5d 1wk 1mo 3mo`. Yahoo caps how far back
  intraday data goes (about 7 days for `1m`, 60 days for other minute bars, 730 days for hourly).
- `start` / `end`: `date`, `datetime` or ISO string. Naive values are UTC; `end` is exclusive.
- `prepost`: include pre- and post-market bars (intraday only).
- `timeout`, `retries`, `backoff` (keyword-only, on `Ticker(...)` and `download`): seconds
  to wait for each response (default `30`); how many times a failed request is retried
  (default `3`); and the cap on the wait before the first retry (default `1` second). The
  cap doubles with each retry, and each actual wait is random between 0 and the cap, so
  symbols that fail together in `download` don't all retry at the same moment.
  Retried are HTTP 429, any 5xx, and transport failures (timeout, DNS or connection error);
  other responses, such as a 404, are not.
  A setting of the wrong type (say `retries=1.5`, or a `bool` for any of the three) raises
  `TypeError`; an out-of-range value (`timeout <= 0`, a negative `retries` or `backoff`)
  raises `ValueError`.

## Errors

All errors subclass `polars_yahoo.YahooError`:
`TickerNotFoundError` (unknown or delisted symbol), `RateLimitError`
(HTTP 429 persisted after retries with exponential backoff), `NetworkError`
(no HTTP response at all, after retries: timeout, DNS or connection failure; carries `reason`) and
`ResponseError` (any other unusable response; carries `status` and `reason`).
`download` skips failing symbols with a warning. With `raise_errors=True` it raises the
first failure as soon as it arrives and cancels the requests that have not started yet.

## What is deliberately missing

No price repair heuristics, no quote/info/fundamentals, no caching, no
async API. The scope is kept small on purpose.

## Development

```bash
uv sync
uv run pytest            # offline tests, network is faked
uv run pytest -m live    # one round trip against Yahoo
```
