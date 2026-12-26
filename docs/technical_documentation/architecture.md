# System Architecture

## Overview

FundPrices collects dated fund, ETF and stock prices and end-of-day FX rates from
several sources, stores them as CSV in this repository, and publishes a daily summary
of what moved. GitHub is the only storage: a scheduled Actions workflow fetches,
writes and commits.

The whole application is one module, `scrape_fund_price.py`, with one test module,
`test_scrape_fund_price.py`. Both are laid out in banner-headed sections, in this
order in the module: storage helpers; models; configuration files (the five readers
together); HTTP; Yahoo prices; Financial Times; investing.com; dispatch, retries and
the daily scrape; price storage; FX rates; backfill and the closed-holdings import;
dividends (Yahoo events; storage and merge; issuer sources; estimates and the upcoming
file; the daily update and the rebuild); UK CPI; UK Bank Rate; daily summary; command
line. The test module follows the same order, feature by feature, after a shared
support block.

## Modes

One entry point, five modes, selected by command-line flags:

| Mode | Flag | Reads | Writes |
|------|------|-------|--------|
| Daily run | *(none)* | `funds.txt`, `fx_pairs.txt`, `distributions.txt`, `dividend_sources.txt` | every output file |
| Rebuild | `--backfill --from DATE` | `funds.txt`, `fx_pairs.txt` | price and FX files (no summary) |
| Closed-holding import | `--import-closed` | `closed_holdings.txt` | `prices_history.csv` only |
| Dividend rebuild | `--backfill-dividends [--from DATE]` | `funds.txt`, `distributions.txt`, `dividend_sources.txt` | the dividend files only |
| Ad-hoc export | `--history SYMBOL --start DATE` | nothing | `history_<SYMBOL>_<START>_<END>.csv` |

The daily run takes two options: `--data-dir DIR` reads and writes `DIR` in place of `data/`, and
`--no-browser` leaves out the FT scraping fallback, so Playwright need not be installed.

## Components

### 1. Source handlers

Every handler returns a list of `Quote(date, price, currency)`, oldest first.
`scrape_fund_quotes()` is the single dispatch point.

| Code | Source | Route | Reports date | Reports currency |
|------|--------|-------|:---:|:---:|
| `YA` | Yahoo Finance | `yfinance` daily bars | yes | yes |
| `FT` | Financial Times | two plain HTTP requests; falls back to scraping | yes | yes |
| `IV` | investing.com | one plain HTTP request | yes | no — supplied by config |

The `YH` and `MS` Playwright scrapers were removed in #110; the FT fallback, which
scrapes a page showing only the current price (so its quote carries the run date and
no currency), is the only scraping route left.

`GF` is a deprecated alias of `YA`, canonicalised by `canonical_source()` with a
warning that names the offending line.

**Design decisions**

- **Dated quotes, not "today's price".** The date stored is the date the source
  reports. Weekends and holidays therefore produce no rows instead of repeating the
  previous close.
- **Daily bars over summary endpoints.** Yahoo's summary endpoint carries no price
  date and is stale for mutual funds.
- **Prices are stored as quoted.** Yahoo and investing.com both hold float32; values
  are round-tripped to the shortest exact decimal rather than rounded, so a 4 dp
  price or a half-penny tick survives. Currencies are kept as the source spells them:
  `GBp`, `GBX` and `GBP` are distinct and nothing is converted.
- **The browser is lazy.** `LazyBrowser` starts Chromium only if a fund actually needs
  scraping. With the current configuration no daily run starts it; it remains as the
  FT fallback.
- **No intraday or provisional price is stored (#78, #83, #84).** A run during market
  hours would otherwise store an intraday price, because Yahoo serves the running
  session's bar with the latest trade as its close. `fetch_yahoo_quotes()` therefore drops
  a priced newest bar while `session_still_open()` says its regular session has not
  ended. Conversely, when Yahoo
  serves the newest bar with a *null* close after the session, the close is read from the
  chart metadata by `closing_price_from_metadata()`, but only if it provably traded on the
  bar's date and the session is over; any doubt drops the bar. FT's dated endpoint has no
  session times, so `fetch_ft_quotes()` stores a row only once `ft_row_settled()` says
  16:00 New York (`FT_SETTLED_HOUR`) on its date has passed; the 22:10 UTC run is after
  that all year round. A zero-volume bar more than `UNTRADED_SPIKE_RATIO` (1.2) from both
  neighbours is dropped as another listing's price (`is_untraded_spike()`), and on a `GBp`
  line a bar more than `QUOTING_UNIT_FACTOR` (50) below the median is in pounds and is
  rescaled to pence first (`pence_from_pound_quoted_bars()`). The undated
  scraping fallback is not covered by these.
- **A large move waits for a second close.** `collect_prices()` passes every fund's
  fetched quotes through `guard_quotes()` before publishing them: a close more than
  `PRICE_GUARD_MAX_MOVE_PCT` (20) from the last close kept before it is stored only once
  the next close lies within the limit of it. Unlike `is_untraded_spike()` it covers the
  newest bar, traded bars and every source; EWQX.L's newest bar of 2026-12-18, another
  listing's price 28% above the day before, is the case it was added for. Held closes
  are `HeldClose` rows on `ScrapeResults.held` and Attention lines in the summary.

### 2. Configuration

Five text files, each validated in full before any network call, with errors naming
the line.

- **`funds.txt`** — `<source>,<lookup_id>[,<alias>[;<alias>...]]`. The instruments
  priced every day. A fund is fetched once on its lookup id and published under every
  alias, so it can change source without stranding its history.
- **`fx_pairs.txt`** — six-letter pairs such as `USDGBP`, meaning GBP per 1 unit of
  the foreign currency. The slash spelling is rejected so the direction cannot be
  confused with the market convention.
- **`closed_holdings.txt`** —
  `<identifier>,<source>,<lookup_id>,<currency>,<start>,<end>`. Instruments held once
  and no longer priced. Kept apart from `funds.txt` precisely so the daily run cannot
  reach them.
- **`distributions.txt`** —
  `<identifier>,<frequency>,<xd-dates>,<pay-offset-days>[,<last-amounts>[,<as-of>]]`.
  Hand-kept dividend schedules for instruments no source covers, chiefly the FT-sourced
  OEICs, whose ex-dates and pay dates the fund fixes. The identifier must be published by
  `funds.txt` or `closed_holdings.txt`. A missing file means no entries.
- **`dividend_sources.txt`** —
  `<identifier>,<source>,<source-id>` (SPEC-011). The issuer's own distribution table for
  one instrument: source `IS` is the iShares UK product page (the id its product id); SPEC-012 adds `IV` (Invesco, CUSIP), `SS` (SSGA workbook, ISIN), `Q4` (Q4 Inc IR feed, host/MIC) and `ET` (etnet, HK code).
  Separate from `funds.txt` because that file's source names where a *price* comes from
  and an instrument has exactly one; a dividend source is a second fact (an FT-priced fund
  can take its dividends from iShares). The identifier must be published by `funds.txt`,
  two lines may not name one instrument, and a missing file means no entries.

### 3. Storage

All under `data/`, which is gitignored but whose files are tracked: workflows stage
them with `git add -f`. (Because they are tracked, a plain `git add -A` also stages
them.)

| File | Content | Written by |
|------|---------|------------|
| `prices_history.csv` | every `Fund,Date,Price,Currency` row, including closed holdings | daily, rebuild, import |
| `latest_prices.csv` | newest row per currently priced fund | daily, rebuild |
| `prices_history_90_days.csv` | last 90 calendar days, currently priced funds only | daily, rebuild |
| `latest_<identifier>.price` | one price, for single-value consumers | daily, rebuild |
| `fx_history.csv`, `latest_fx.csv` | `Pair,Date,Rate` at 6 dp | daily, rebuild |
| `dividends_history.csv` | `Fund,ExDate,PayDate,Amount,Currency,Source`: every past ex-date | daily, dividend rebuild |
| `dividends_upcoming.csv` | `Fund,ExDate,PayDate,Amount,Currency,Status,AsOf`: the next dividend, `declared` or `estimated` | daily, dividend rebuild |
| `uk_cpi.csv` | `Month,Index,Series,AsOf`: the ONS CPI index D7BT (2015=100), monthly from 2015-01 | daily |
| `uk_bank_rate.csv` | `Month,Rate,Series,AsOf`: the Bank Rate in force at each month end (percent a year), monthly from 2015-01 | daily |
| `daily_summary.csv`, `daily_summary.md` | new, old, delta and percent delta; the Markdown also lists the dividends that are new today | daily |

**Design decisions**

- **Keyed upsert.** History is keyed on `(Fund, Date)`. An incoming row replaces the
  stored row with the same key, so corrections apply and re-runs cannot duplicate.
- **Deterministic output.** Rows are sorted by date then fund, and every file is
  written with LF endings on every platform, so an unchanged day is an empty diff.
- **Latest never goes backwards (#78).** The "latest" files (`latest_prices.csv` and
  `latest_<identifier>.price`) never take a row older than the newest stored one:
  `newest_stored_rows()` supplies the floor and `keep_newer_stored_row()` keeps the stored
  row and prints a warning. The same date still replaces, so corrections apply. History
  stays an upsert and loses nothing; this keeps the latest files, and the 90-day window
  measured from them, from stepping back a day when a later run fetches an earlier date
  than a previous one stored.
- **An FX rate is the New York close (#80).** A day's rate is the rate at 17:00 in New
  York, the close of the bar starting at 16:00 there in Yahoo's hourly bars
  (`new_york_fx_closes()`). New York's own clock is used, so the cut follows the US clock
  change (21:00 UTC in summer, 22:00 UTC in winter). A day is stored only once its cut has
  passed, so no rate is provisional and a run at any time afterwards gives the same
  value. Yahoo's daily FX bar is not used for recent days because its `Close` is the rate
  at the start of the day. Hourly bars exist for about two years
  (`FX_HOURLY_HISTORY_DAYS`, 729), so older dates, reached only by a rebuild, use the
  daily bar's opening rate.
- **Three owners, no overlap.** The daily run and the rebuild own the identifiers in
  `funds.txt`; the import owns the identifiers in `closed_holdings.txt`. A rebuild
  only touches identifiers it is given, and only ever promotes configured funds into
  the "current" files, so none of the three can undo another's work.
- **The dividend files follow the same rules.** The history is a keyed upsert on
  `(Fund, ExDate)`, the daily run only ever adds or corrects, and a rebuild replaces only
  the Yahoo rows (`Source` `YA`) and, where the issuer's page was read, the issuer's
  (`IS`, `IV`, `SS`, `Q4`, `ET`), never the `config` rows from `distributions.txt`. Which source may replace
  which is a ranking: an issuer beats `YA` beats `config`, so Yahoo's daily upsert cannot blank
  a pay date the issuer supplied. The
  upcoming file is a state, not a log: projections are recomputed every run and a
  declared row stays until Yahoo names another date or the dividend is a week past and in
  the history. `Amount` is stored in the instrument's price currency and never converted,
  so a pence line stays in `GBp`. The file knows nothing about holders.
- **A rebuild deletes carefully.** It removes weekend rows and rows with no currency
  (the scrape-dated legacy data it exists to replace) but keeps currency-bearing rows
  a source happened to omit, because sources intermittently drop real trading days.

### 4. Automation

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `scrape.yml` | one run, 22:10 UTC; `scrape.yml` is canonical. Also manual (the owner's workstation triggers it at 22:10 UTC) | daily run, then commit and push |
| `backfill.yml` | manual only | rebuild from a chosen date |
| `test.yml` | push and pull request | tests on Python 3.10, 3.12 and 3.14 with both coverage gates |

- 22:10 UTC is after the US close all year round (21:00 UTC in winter, 20:00 UTC in
  summer); a fund's NAV, published the next morning, comes in the next day's run. GitHub
  starts scheduled runs hours late, so the time is a "not before"; the workstation's
  manual trigger starts at once.
- `scrape.yml` and `backfill.yml` share a concurrency group so they cannot push at
  the same time.
- Commit steps run with `if: always()`, so a partial run still saves what it fetched.
- The Playwright browser is cached on the resolved Playwright version; on a hit
  nothing is downloaded. `test.yml` launches Chromium as a canary for a runner image
  that drops a needed library.
- The closed-holding import has no workflow. It is a one-off, run locally and
  committed.
- `sidecar/` runs the daily run outside GitHub, for a program that asks for it, and commits
  nothing: [`sidecar/README.md`](../../sidecar/README.md).

## Data flow: daily run

```
funds.txt ──> read_fund_specs ──> collect_prices ──> write_results
                                     │  per fund: fetch_with_retries(scrape_fund_quotes)
                                     │  on failure: carry the last known row forward
fx_pairs.txt ─> read_fx_pairs ──> collect_fx_rates ──> write_fx_results
                                                        │
funds.txt + distributions.txt ──┐
dividend_sources.txt ───────────┴─> update_dividends ──> dividends_history.csv
                                     │  per YA fund: fetch_with_retries(events, declared)
                                     │  per source line: fetch_with_retries(issuer page),
                                     │    apply_issuer_table: pay dates, amounts, declared
                                     └─> build_dividend_upcoming ──> dividends_upcoming.csv
                                                        │
(ONS D7BT) ──> update_uk_cpi ──> uk_cpi.csv
                                     │  one fetch_with_retries(fetch_uk_cpi); a bad response keeps the file
                                                        │
(BoE Bank-Rate.asp) ──> update_uk_bank_rate ──> uk_bank_rate.csv
                                     │  one fetch_with_retries(fetch + month ends); a bad page keeps the file
                                                        │
history + fx ──> build_price_summary / build_fx_summary ──> write_summary
                                                        │
                                   failures? ──> exit 1 (after everything is written)
```

Prices, FX, dividends and the summary are written independently, so a problem with one
never costs another its day of data. The process exits non-zero only after every file that
could be written has been.

## Error handling

- **Per-instrument isolation.** One failing fund, pair or closed holding never stops
  the others.
- **Retries, then the last known price.** Each fetch is tried `MAX_PRICE_ATTEMPTS`
  times. If all fail, the fund's last stored row is carried into `latest_prices.csv`
  under its original date; no row is invented for today and no error string is ever
  written to a data file. A fund with no stored history simply has no row.
- **Failures are loud.** They are listed on `ScrapeResults.failures`, marked `!` in
  the daily summary, printed, and turn the Actions run red.
- **Staleness is visible.** An instrument whose newest price is more than
  `STALE_AFTER_DAYS` old is marked `~` so it is not mistaken for a flat day.
- **Imports assert the currency.** A closed holding whose source reports a different
  currency from the one configured is skipped, because that means the lookup
  resolved to a different listing.

## Security and conduct

- Actions authenticate with the built-in `GITHUB_TOKEN`; there are no secrets in code
  or configuration.
- Only public price data is collected, and the repository is public by design.
- FT and investing.com are reached through undocumented endpoints. FT requests are
  paced during a rebuild, and investing.com is used only for one-off imports, never
  on a schedule.

## Technology stack

- **Python 3.10+** (CI covers 3.10, 3.12 and 3.14)
- **yfinance**, **requests**, **numpy** for fetching and exact price formatting
- **playwright** for the scraping fallback
- **unittest** and **coverage**, with gates of 90% overall and 95% on
  `scrape_fund_price.py`
- **GitHub Actions** for scheduling, storage and CI

## Performance

- **Test suite**: unit tests use mocks only and finish in seconds; live functional tests
  hit the real sources and skip when one is down. Run `make test-coverage` for the
  current test count and coverage figures rather than relying on a snapshot here.
- **Daily run**: dominated by network time; no browser is started on the normal path.
- **Rebuild from 2023**: a few minutes, paced by the deliberate pause between FT
  requests.
