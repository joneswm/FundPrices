# FundPrices

A Python application that collects dated fund, ETF and stock prices and end-of-day FX rates from several sources, stores them as CSV in this repository, and publishes a daily summary of what moved.

## Features

- **Multi-source support**: Yahoo Finance API, the Financial Times and investing.com over plain HTTP; the FT fetch falls back to Playwright scraping, the only scraping route left (the Yahoo and Morningstar scrapers were removed in #110)
- **True price dates and currencies**: every row carries the date and currency the source reports, so weekends and holidays are absent rather than repeated
- **FX rates**: end-of-day rates for a configured set of currency pairs
- **Daily summary**: new price, old price, delta and percent delta for every instrument
- **History rebuild**: stored history can be rebuilt from the sources back to any date
- **Closed holdings**: one-off imports for instruments no longer held, kept out of the daily run
- **Dividend calendar**: every past ex-date Yahoo knows, the next declared one, and a projection from the pattern when none is declared; a hand-kept `distributions.txt` covers the instruments no source does, and `dividend_sources.txt` adds the issuer's real pay dates and declared amounts (SPEC-011, SPEC-012)
- **UK CPI**: the ONS consumer price index (series D7BT), monthly from 2015, published as `uk_cpi.csv` for real returns (SPEC-013)
- **UK Bank Rate**: the Bank of England Bank Rate in force at each month end, monthly from 2015, published as `uk_bank_rate.csv` for the Sharpe ratio (SPEC-014)
- **Identifier aliases**: one fetch published under several identifiers
- **History export**: any Yahoo symbol's dated closes for a date range, as a CSV of history rows
- **Automated execution**: a scheduled GitHub Actions workflow collects and commits the data
- **Resilience**: retries, then the last known price; one failure never stops the run
- **Testing**: a mocked suite that needs no network, live-source tests behind `FUNDPRICES_LIVE`, and both coverage gates enforced in CI

## Quick Start

### Using the Dev Container

The repository includes a standard [Dev Container](https://containers.dev/) (`.devcontainer/`),
which works with VS Code ("Reopen in Container") and GitHub Codespaces. It will automatically:
- Set up Python 3.12 environment
- Install all dependencies from requirements.txt
- Install Playwright with Chromium browser
- Configure VS Code with Python extensions

### Manual Setup

#### Prerequisites
- Python 3.10 or higher (CI tests 3.10, 3.12 and 3.14)
- Internet connection

#### Installation
```bash
# Clone repository
git clone https://github.com/joneswm/FundPrices.git
cd FundPrices

# Install dependencies
pip install -r requirements.txt

# Install Playwright browsers
playwright install chromium
```

### Configuration
Create or edit `funds.txt`. Each line is `<source>,<lookup_id>[,<alias>[;<alias>...]]`.
Blank lines and `#` comments are ignored.
```
FT,GB00B1FXTF86             # Financial Times
YA,AAPL                     # Yahoo Finance API
YA,0P00000YAN,JFM0003373    # fetched once, published under both identifiers
```

**Identifier aliases**: the optional third field lists extra identifiers to publish
the same price under, separated by `;`. The price is fetched **once** using the
second field. This lets a fund change source without breaking anything keyed on its
old identifier: its history simply continues under both.

The configuration is validated before any network call, so a malformed line, an
empty or self-referencing alias, or an identifier repeated anywhere in the file
fails immediately with the line number.

**Note**: `YA` uses the Yahoo Finance API and takes that service's own ticker
symbols (e.g. `AAPL`, `IDTG.L`, `0P00000YAN`). The older code `GF` still works and
warns; it dated from a brief spell using Google Finance.

### Closed Holdings

Instruments that were held once and are no longer priced daily live in
`closed_holdings.txt`, deliberately apart from `funds.txt`. Each line is
`<identifier>,<source>,<lookup_id>,<currency>,<start>,<end>`.

```
BKCH,YA,BKCH.L,USD,2023-01-03,2024-02-16
BMV7ZZ3,FT,SEAL:LSE:GBX,GBX,2024-03-21,2024-10-25
```

The daily scrape reads only `funds.txt`, so nothing here is ever fetched on a
schedule. The windows are imported once:

```bash
python scrape_fund_price.py --import-closed
```

The import writes `prices_history.csv` and nothing else. `latest_prices.csv`, the
90-day window and the `.price` files all answer "what is this worth now", and a
fund that stopped trading has no answer; writing one would churn against the next
daily run. A rebuild leaves these rows alone, because `--backfill` only touches
the identifiers it is given.

`identifier` is what the history is published under and `lookup_id` is what the
source is asked for. The two differ when a SEDOL outlives the ticker its fund
traded under: `BMV7ZZ3` is one HANetf sub-fund that has traded under three names.

`currency` is asserted against what the source reports, so a lookup that resolves
to a different listing fails loudly instead of importing a full window of
plausible wrong prices. That check exists because FT's ISIN lookup silently
redirected one of these funds to its German EUR line and returned 288 quotes for
a holding priced in USD.

The end date is inclusive for every source. Yahoo's daily bars treat it as
exclusive, so the import asks for one day more and clips the result.

### Dividends

The daily run also publishes a dividend calendar beside the prices: what each `YA`
instrument has paid (`dividends_history.csv`) and what it is expected to pay next
(`dividends_upcoming.csv`). Both carry the same identifiers as the price files, under
every alias.

- **History**: one row per instrument and ex-date, the gross amount per share **in the
  instrument's price currency**, so a pence line stays in `GBp` exactly as its prices
  do. Yahoo does not give pay dates for past dividends, so `PayDate` is empty unless the
  issuer's table fills it in (see `dividend_sources.txt` below). Re-running replaces a
  row whose amount changed and never duplicates one.
- **Upcoming**: `declared` when Yahoo names a next ex-date (and pay date, where it has
  one); otherwise `estimated`, projected from the last twelve months: the frequency is
  read from the spacing of the ex-dates (monthly, quarterly, semi-annual or annual),
  the next ex-date is the last plus that period, the amount is the last paid. Yahoo's
  calendar carries no declared amount, so a declared row shows the last paid amount,
  unless the issuer has announced it (`dividend_sources.txt`), in which case the row
  carries the issuer's pay date and stated amount.
  An instrument that has paid nothing and has nothing declared has no row. A row
  leaves a week after its ex-date once the dividend is in the history.
- The first run reads Yahoo's whole dividend history; later runs re-read the last 400
  days. Rebuild the Yahoo rows from the source (for example after adding an instrument
  to `funds.txt`) with:

```bash
python scrape_fund_price.py --backfill-dividends                  # everything
python scrape_fund_price.py --backfill-dividends --from 2021-12-01
```

#### `dividend_sources.txt`: the issuer's own dates

Yahoo gives a past dividend's ex-date and amount and nothing else. The issuer of
each instrument that pays, or its exchange partner, lists every distribution with its
ex-date, payable date and amount, so a line in `dividend_sources.txt` adds the real pay
date. One line per instrument:

```
<identifier>,<source>,<source-id>

IGLS.L,IS,251804
IE00B0M63516,IS,251853
QQQ,IV,46090E103
GLTL.L,SS,IE00B6YX5L24
KNSL,Q4,ir.kinsalecapitalgroup.com/XNYS
0639.HK,ET,639
```

| Field | Meaning |
|-------|---------|
| `identifier` | An identifier from `funds.txt` (lookup id or alias). An FT-priced fund may be named: `IE00B0M63516` is an iShares ETF with no Yahoo route, and takes its whole dividend history from here |
| `source` | `IS`: iShares UK (`www.ishares.com/uk`). `IV`: Invesco's fund-data API. `SS`: SSGA's historical-distributions workbook for the SPDR ETFs. `Q4`: a Q4 Inc investor-relations feed. `ET`: etnet's dividend records for Hong Kong stocks (SPEC-012) |
| `source-id` | `IS`: the product id in the fund page's URL, `.../individual/en/products/<id>/...`; one id per share class, take the distributing class that matches the instrument (`https://www.ishares.com/uk/product-sitemap.xml` lists every id). `IV`: the fund's CUSIP. `SS`: the fund's ISIN. `Q4`: `<ir host>/<exchange MIC>`, the ticker being the identifier. `ET`: the HK code without leading zeros (`639` for 0639.HK) |

The daily run fetches each configured document once (one second apart; the iShares pages are
1.5 to 3 MB; the SSGA workbook is one download shared by every `SS` line) and merges it, keyed on `(Fund, ExDate)`:

- a row gains its `PayDate` and its `Source` becomes the code of the source (`IS`, `IV`, `SS`, `Q4` or `ET`); a distribution Yahoo lacks is
  inserted
- the amount stays **Yahoo's when the two agree** (within the issuer's rounding: it shows
  four decimals of pounds, so a pence amount loses digits) and is **the issuer's when they
  differ**; the issuer states pounds, a `GBp` row takes them times 100
- a Yahoo row a day away from the issuer's date with the same amount is the same dividend:
  the issuer's date wins
- a distribution with an ex-date still to come is the instrument's `declared` upcoming row
  with the issuer's pay date and stated amount, replacing the estimate and any date Yahoo
  gave; it is listed in the summary's Dividends section once
- an issuer row is never replaced by Yahoo's or by `distributions.txt`, so a day the issuer
  does not answer takes nothing away; a page that fails (network, status, or a page that
  has changed) is a line under "Attention" in the summary, never stops the run or turns
  it red, and the instrument keeps its rows

`--backfill-dividends` also rebuilds the issuer rows from the source. The file is validated
with `funds.txt` before any network call and a bad line fails with its line number.
Every instrument that pays has a source: the ten iShares funds (`IS`), QQQ (`IV`),
GLTL.L (`SS`), KNSL (`Q4`) and 0639.HK (`ET`). Etnet's rights-issue rows are skipped, and
a special and a final dividend on one ex-date are one row. The research is in
[docs/research/dividend_pay_date_sources.md](docs/research/dividend_pay_date_sources.md),
the design in [specs/012-pay-date-sources](specs/012-pay-date-sources/spec.md).
An `estimated` row projects its pay date from the last real lag, so it carries one now
that the history does; the issuer's declared row replaces it when announced.

#### `distributions.txt`: instruments no source covers

Instruments with no source at all have no dividend feed, but their ex-dividend (XD)
and payment dates are fixed by the fund and printed on its factsheet. List them in
`distributions.txt`, one line each:

```
<identifier>,<frequency>,<xd-dates>,<pay-offset-days>[,<last-amounts>[,<as-of>]]

GB00B1FXTF86,semiannual,03-01;09-01,30,0.0821;0.0794,2026-10-01
```

| Field | Meaning |
|-------|---------|
| `identifier` | An identifier from `funds.txt` (lookup id or alias) or `closed_holdings.txt` |
| `frequency` | `monthly`, `quarterly`, `semiannual` or `annual` |
| `xd-dates` | `;`-separated `MM-DD` ex-dates, as many as the frequency pays a year (12, 4, 2, 1) |
| `pay-offset-days` | Days from each ex-date to the payment |
| `last-amounts` | Optional. Gross amount per share for each ex-date, same order, in the unit the identifier's price is quoted in; leave an entry empty if unknown |
| `as-of` | Optional, with `last-amounts`: the date the amounts were checked |

A line gives the instrument an `estimated` row (its next XD on or after today, for that
slot's amount) and takes precedence over the pattern for that instrument. With `as-of`,
the latest occurrence of each ex-date on or before it also becomes a `config` row in
`dividends_history.csv`; without it the amounts feed estimates only. Update the amounts
and the date after each payment: an old amount is projected forward, not noticed.
Closed holdings may be listed for their past dividends; they never get an upcoming row.
The file is validated before any network call, like `funds.txt`, and a malformed line
fails with its line number. It ships with a commented header and no entries.

### UK CPI

The daily run also publishes the UK consumer price index, `data/uk_cpi.csv`, so a consumer
can deflate returns into today's pounds. It is the ONS series **D7BT** (CPI INDEX 00: ALL
ITEMS, 2015 = 100), monthly from January 2015, read from the ONS time-series endpoint
(`https://www.ons.gov.uk/economy/inflationandpriceindices/timeseries/d7bt/mm23/data`) with
one request per run. There is nothing to configure.

- A month the ONS has revised replaces the stored one. `AsOf` is the date the row was last
  published or revised, so an unchanged month keeps its date and a run that reads the same
  numbers leaves the file unchanged. A stored month the response lacks is kept
- `Index` is the ONS's own text (`144.1`), never reformatted
- A failed request, or a response that has changed (another series, no months, a missing
  month, a bad number), leaves the last published file as it was and is a `uk_cpi` line
  under "Attention" in the summary, without turning the run red; the index changes once a month,
  so the file is rarely anything but the same data re-read

The design is [specs/013-uk-cpi](specs/013-uk-cpi/spec.md).

### UK Bank Rate

The daily run also publishes the Bank of England's Bank Rate, `data/uk_bank_rate.csv`, the
risk-free rate a consumer needs for a Sharpe ratio. It is read from the Bank's Bank Rate history
page (`https://www.bankofengland.co.uk/boeapps/database/Bank-Rate.asp`, a table of the date and
rate of every change) with one request per run. There is nothing to configure.

- One row per month from January 2015 to the current month, no gaps: `Rate` is the rate in force
  at the end of the month (the newest change dated on or before its last day), so a month with no
  change repeats the rate. The current month carries the rate in force on the run date
- `AsOf` is the date the row was first published or last changed, so an unchanged month keeps its
  date and a run that reads the same page leaves the file unchanged. A changed rate for a past
  month replaces its row
- `Rate` is the Bank's own text (`4.00`, `5.25`), never reformatted
- This is not the database series IUMABEDR: the Bank's `robots.txt` disallows its database CSV
  routes, and robots is honoured. The history page lists the same official rate
- A failed request, or a page that has changed (no table, a bad date or rate, a duplicate date,
  history that does not reach back to 2014-12-31), leaves the last published file as it was and is
  a `uk_bank_rate` line under "Attention" in the summary, without turning the run red

The design is [specs/014-uk-bank-rate](specs/014-uk-bank-rate/spec.md).

### Usage

#### Rebuild History (Backfill)

Rebuild stored history from source data, e.g. after changing a fund's source:

```bash
python scrape_fund_price.py --backfill --from 2021-12-01
```

This replaces stored rows from that date onward with what the sources report, and
prints a reconciliation report. It can also be run from the Actions tab via the
**Rebuild Price History** workflow. It is manual only and never scheduled.

Rows the sources omit are kept if they were themselves source-derived, so an
intermittent gap in a source cannot delete real trading days.

#### Normal Mode (Scrape Current Prices)
```bash
# Run once to scrape current prices from configured funds
python scrape_fund_price.py

# The same, read and written in another directory, and without the browser
# fallback, so Playwright is not needed
python scrape_fund_price.py --no-browser --data-dir /path/to/dir

# Run the mocked test suite
./run_tests.sh unit
```

#### Price Resilience

If a source fails, the scraper does not write an error into your price files. Each fund is
retried up to 3 times (`MAX_PRICE_ATTEMPTS`), and if every attempt fails its most recent
stored row is carried into `latest_prices.csv` under the date that price really belongs to.
No row is invented for today, and a fund with no stored history simply has no row. Funds
that fell back are listed on the returned results' `.failures`, marked `!` in the daily
summary, and turn the Actions run red once everything else has been written.

A red run means data is missing: a price, an FX rate or Yahoo's dividends. A pay-date
source, the UK CPI or the Bank Rate that could not be read is a line under "Attention" in
the summary and the run stays green, since everything already stored stands.

#### Newest-Bar Guard

A close that moves more than `PRICE_GUARD_MAX_MOVE_PCT` (20%) from the close before it is
not stored until a later close confirms it, that is lies within 20% of it. A genuine large
move is therefore stored a day late; another listing's price in a bar, which Yahoo
occasionally serves as the newest bar, is never stored. Each held close is a line under
"Attention" in the summary. For the oldest bar of the run's window the close before it is
the stored history's; a close in another currency is not judged, and 0 turns the guard off.

### History Export
```bash
# One symbol's dated closes for a date range, both ends inclusive
python scrape_fund_price.py --history AAPL --start 2024-01-01 --end 2024-12-31

# From a start date to the latest bar
python scrape_fund_price.py --history MSFT --start 2024-11-01

# View help for all options
python scrape_fund_price.py --help
```

The symbol need not be in `funds.txt`. The export runs on the same path as the daily run:
each row is dated as Yahoo dates it, carries the currency and is formatted exactly as
`prices_history.csv` would store it, so the file can be pasted into the history. It is
written as `history_<SYMBOL>_<START>_<END>.csv` and nothing else is touched. The fetch is
retried like any other, and a symbol that still fails, or that Yahoo returns no bars for, is
reported in the printed table, writes no file and exits non-zero. The window is checked
before any network call: `--start` is required and not in the future, `--end` not before it.

### Daily Summary

Each run writes a summary of what moved, as both
[`data/daily_summary.md`](data/daily_summary.md) for reading and
`data/daily_summary.csv` for machines. The same table appears on the Actions run page.

Each instrument is compared with its **previous distinct price date**, not with
yesterday: funds, LSE, US and HK instruments keep different calendars, and fund NAVs
arrive a day later than exchange prices. A Friday-to-Monday move is therefore a real
comparison rather than a flat day.

Instruments with no recent price are marked stale (`~`) and those that could not be
fetched are marked `!`, so neither is mistaken for a 0% day. Percent changes are
unit-independent, so `GBp` and `GBP` instruments are directly comparable; absolute
deltas are in each instrument's own currency.

The Markdown summary also has a **Dividends** section listing, once per instrument,
each upcoming dividend that is new today or whose pay date or status changed (an
estimate becoming declared), with ex-date, pay date, amount and currency. It reads
`None` on a quiet day. The CSV summary is unchanged.

Its **Attention** section lists the stale (`~`) and failed (`!`) instruments, each close
the newest-bar guard held back, with its move and the close it was measured against, and
each pay-date source, the UK CPI or the Bank Rate that could not be read. It reads `None` on
a quiet day; the CSV carries only the stale and failed instruments.

### FX Rates

`fx_pairs.txt` lists the exchange rates to snap, one six-letter pair per line:

```
NZDGBP
SGDGBP
USDGBP
HKDGBP
```

**Direction**: rates are **GBP per 1 unit of the foreign currency**. `USDGBP` is about
0.75, meaning one dollar buys 0.75 pounds. This is the inverse of the market convention
`GBP/USD` (about 1.34), and the pairs file rejects the slash spelling so the two cannot
be confused. Rates are stored at 6 decimal places, which `HKDGBP` (about 0.0951) needs.

Output: `data/fx_history.csv` and `data/latest_fx.csv`, both `Pair,Date,Rate`.

**A day's rate is the New York close**: the rate at 17:00 in New York, read from
Yahoo's hourly bars (the close of the bar starting at 16:00 New York; #80). New York's
own clock is used, so the cut is 21:00 UTC in summer and 22:00 UTC in winter. A day is
stored only once its cut has passed, so no rate is provisional, and a run at any time
afterwards gives the same value; each run re-reads the last 10 days. Weekends have no
rate. Yahoo's daily FX bar is not used for recent days: its Close is the rate at the
start of the day (London midnight), not its close.

Yahoo keeps hourly bars for 730 days. Older dates, which only a rebuild reaches, still
come from the daily bars, so rates before about two years ago are the day's opening
rate rather than its close.

## Data Sources

| Source | Code | Method | Example | Status |
|--------|------|--------|---------|--------|
| Yahoo Finance API | YA | API (yfinance) | `yf.Ticker("AAPL").history(...)` daily bars | 28 funds + 5 closed holdings |
| Financial Times | FT | HTTP endpoint, scraping fallback | `https://markets.ft.com/data/funds/tearsheet/historical?s=GB00B1FXTF86` | 6 funds + 1 closed holding |
| investing.com | IV | HTTP endpoint (undocumented) | `https://api.investing.com/api/financialdata/historical/1182866` | 2 closed holdings |

The `YH` (Yahoo Finance) and `MS` (Morningstar) web scrapers were removed in #110, having
been unused since every instrument moved to a dated source; Playwright now serves only
the FT fallback.

`IV` exists for two closed funds that Yahoo and FT no longer price. Like the FT historical route it is an undocumented endpoint, so it is
used only for one-off imports and never on a schedule.

## Output Files

The application creates the following files in the `data/` directory:

### Normal Mode
- `latest_prices.csv`: Most recent prices for each fund (overwritten each run)
- `prices_history.csv`: Complete historical price data, including closed
  holdings imported once from `closed_holdings.txt`
- `prices_history_90_days.csv`: Rolling window of the most recent 90 calendar days
  for the funds currently being priced, derived from the full history on every run.
  A closed holding can have real prices inside that window without being priced now,
  so it is excluded, as it is from `latest_prices.csv`
- `fx_history.csv`: Exchange rates, GBP per 1 unit of the foreign currency
- `latest_fx.csv`: Most recent rate per currency pair
- `dividends_history.csv`: Every past ex-date, one row per instrument and ex-date
- `dividends_upcoming.csv`: The next dividend per instrument, declared or estimated
- `uk_cpi.csv`: The UK consumer price index (ONS D7BT), one row per month from 2015-01
- `uk_bank_rate.csv`: The Bank of England Bank Rate at each month end, one row per month from 2015-01
- `latest_<identifier>.price`: Individual price files for each fund

### History Export
- `history_<SYMBOL>_<START>_<END>.csv`: the symbol's dated closes for the window, in the
  `prices_history.csv` format; `<END>` is today's date when `--end` was not given

### CSV Formats

**Normal Mode (latest_prices.csv)**:
```csv
Fund,Date,Price,Currency
GB00B1FXTF86,2026-09-18,7.15,GBP
SGLN.L,2026-09-18,6317,GBp
```

`Date` is the date the **source** reports the price for, not the date it was
collected. No row is written for a day a source publishes no price, so weekends and
holidays are absent rather than repeating the previous close.

`Currency` is recorded exactly as the source quotes it. `GBp` (pence) and `GBP`
(pounds) are both used by LSE-listed instruments and are deliberately kept distinct;
prices are stored as quoted and are never converted.

**Dividends (dividends_history.csv, dividends_upcoming.csv)**:
```csv
Fund,ExDate,PayDate,Amount,Currency,Source
FLOS.L,2026-05-21,,9.91,GBp,YA
IGLS.L,2026-07-16,2026-07-29,2.4146,GBP,IS
GB00B1FXTF86,2026-09-01,2026-10-01,0.0794,GBP,config

Fund,ExDate,PayDate,Amount,Currency,Status,AsOf
QQQ,2026-12-21,,0.751,USD,estimated,2026-10-26
ABCD,2026-11-19,2026-12-10,0.91,USD,declared,2026-10-26
```

`Amount` is the gross amount per share in `Currency`, as the source quotes it and
never converted. `Source` is `YA` (Yahoo), `IS`, `IV`, `SS`, `Q4` or `ET` (the issuer, `dividend_sources.txt`) or
`config` (`distributions.txt`); an issuer beats `YA` beats `config`. `AsOf` is
the run that produced or last confirmed the row.

**UK CPI (uk_cpi.csv)**:
```csv
Month,Index,Series,AsOf
2015-01,99.3,D7BT,2026-10-27
2026-09,144.1,D7BT,2026-10-27
```

`Month` is `YYYY-MM`. `Index` is the published CPI index with 2015 = 100, as the ONS gives it.
`AsOf` is the date the row was first published or last revised; it does not change while the
value stays the same.

**UK Bank Rate (uk_bank_rate.csv)**:
```csv
Month,Rate,Series,AsOf
2015-01,0.50,UK_BANK_RATE,2026-11-01
2023-08,5.25,UK_BANK_RATE,2026-11-01
```

`Month` is `YYYY-MM`. `Rate` is the official Bank Rate in percent a year in force at the end of
the month, as the Bank words it. `AsOf` is the date the row was first published or last changed.

**History Export (history_AAPL_2024-01-01_2024-12-31.csv)**:
```csv
Fund,Date,Price,Currency
AAPL,2024-01-02,185.64,USD
AAPL,2024-01-03,184.25,USD
```

## Automation

### GitHub Actions
The project includes automated execution via GitHub Actions:

- **Schedule**: one run a day, 22:10 UTC, after the US close all year round. `scrape.yml` is
  canonical for the schedule (`10 22 * * *`). GitHub starts scheduled runs hours late, so this is a
  "not before" time; the owner's workstation also triggers the run by hand at 22:10 UTC, which
  starts at once
- **Manual triggers**: Run on-demand from GitHub Actions tab
- **Output**: Automatically commits results to the repository

### Local Automation
```bash
# Mirror the schedule of scrape.yml: 22:10 UTC, after the US close. Prices are
# end-of-day, so running more often fetches the same rows again.
10 22 * * * cd /path/to/FundPrices && python scrape_fund_price.py
```

### Beside a Consumer

`sidecar/` builds a container that runs the scraper when another program asks for it and
publishes the files in a directory: [`sidecar/README.md`](sidecar/README.md).

## Documentation

### Core Documentation
- [Constitution](constitution.md) - **Project principles and standards**
- [**GitHub Issues**](https://github.com/joneswm/FundPrices/issues) - **Task tracking (source of truth for work to be done)**
- [Specifications](specs/README.md) - **Spec Kit specifications for features (primary development approach), with what each one delivered**

### Technical Documentation
- [Technical Documentation](docs/technical_documentation/README.md) - index, and the table of which file owns which fact
- [API Reference](docs/technical_documentation/api_reference.md)
- [Architecture](docs/technical_documentation/architecture.md)
- [Deployment Guide](docs/technical_documentation/deployment.md)
- [Troubleshooting](docs/technical_documentation/troubleshooting.md)

### Development Guides
- [Development Guide](docs/technical_documentation/development_guide.md)
- [TDD Workflow](docs/technical_documentation/tdd_workflow.md) - **🚨 MANDATORY**
- [IDE Setup Guide](docs/technical_documentation/ide_setup.md)
- [Development Tools Config](docs/technical_documentation/dev_tools_config.md)

### Historical Reference
- [Archived User Stories](docs/archive/user_stories/README.md) - **Legacy user stories (100% complete)**
- [Implementation Status](docs/user_stories/implementation_status.md) - Frozen record of the legacy user stories; current status is in `specs/README.md` and GitHub Issues
- [Spec Kit Assessment](docs/archive/spec_kit_assessment.md) - **Archived: why Spec Kit was adopted**

## Development Status

- **Open work**: [GitHub Issues](https://github.com/joneswm/FundPrices/issues)
- **What each feature delivered**: [`specs/README.md`](specs/README.md), one entry per spec
- **New features**: open an issue, then create a spec in `specs/XXX-feature-name/`
- **Legacy record**: the 27 user stories that predate Spec Kit are all complete and archived under
  [`docs/archive/user_stories/`](docs/archive/user_stories/README.md); their
  [implementation status](docs/user_stories/implementation_status.md) is frozen

## Testing

```bash
./run_tests.sh unit       # the default: the mocked suite, no network needed
./run_tests.sh live       # also the tests that hit the live sources
./run_tests.sh coverage   # the mocked suite with both coverage gates
./run_tests.sh all        # everything, live tests included
```

`python test_scrape_fund_price.py` and `python sidecar/test_sidecar.py` run the mocked suites
directly. The live-source tests run
only when the environment variable `FUNDPRICES_LIVE` is set (`./run_tests.sh live` sets it),
and skip when a source is down. The coverage gates, 90% overall and 95% on each of
`scrape_fund_price.py` and `sidecar/sidecar.py`, live in `.coveragerc` and are enforced in CI.

The test suite includes:
- Unit tests for all functions, with external dependencies mocked
- Live tests against the real sources
- Error handling and edge case testing

## Dependencies

- `yfinance`: Yahoo Finance API for prices, FX rates and historical data
- `requests`: FT and investing.com HTTP endpoints
- `numpy`: float32 round-tripping, so prices are stored exactly as quoted
- `playwright`: Scraping fallback and browser automation
- `coverage`: Code coverage measurement

**Versions are defined in [`requirements.txt`](requirements.txt)** and kept current by Dependabot.
The list above names what each dependency is for; it deliberately omits version pins so it
cannot drift out of sync with the actual requirements.


## Development Environment

- **Dev Container**: Python 3.12 environment with automatic dependency installation
- **AGENTS.md**: Project-specific guidelines for AI coding agents
- **TDD Workflow**: Enforced test-driven development process

### AI Agent Guidelines

AI coding agents should read `AGENTS.md` for project-specific instructions including:
- Common commands and testing procedures
- Project structure and key files
- Code style and TDD requirements
- Configuration formats and data sources

## Contributing

**🚨 MANDATORY: All contributions MUST follow Test-Driven Development (TDD)**

The maintainer commits directly to `main` (see the [constitution](constitution.md),
section 7). Everyone else:

1. Fork the repository
2. Create a feature branch
3. **Follow TDD workflow**: RED-GREEN-REFACTOR cycle
4. Write tests first, then implementation
5. Ensure all tests pass and both coverage gates hold (90% overall, 95% on `scrape_fund_price.py`)
6. Update documentation
7. Submit a pull request

### TDD Requirements
- **RED Phase**: Write failing test first
- **GREEN Phase**: Write minimal code to pass test
- **REFACTOR Phase**: Improve code while keeping tests green
- **No exceptions**: TDD is mandatory for all development

See [TDD Workflow](docs/technical_documentation/tdd_workflow.md) and [Development Guide](docs/technical_documentation/development_guide.md) for detailed guidelines.

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Support

For issues and questions:
- Check the [Troubleshooting Guide](docs/technical_documentation/troubleshooting.md)
- Open an issue on GitHub
- Review existing issues and discussions