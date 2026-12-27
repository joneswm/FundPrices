import argparse
import contextlib
import csv
import datetime
import decimal
import html
import io
import json
import logging
import math
import os
import re
import statistics
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from typing import NamedTuple
from zoneinfo import ZoneInfo

import numpy as np
import requests
import yfinance as yf

# Warnings go to this logger; the command line sends them to stderr as
# "WARNING: <message>". Reports and the summary are printed to stdout.
log = logging.getLogger("fundprices")

# Default configuration - can be overridden for testing
DATA_DIR = "data"
FUNDS_FILE = "funds.txt"
CLOSED_HOLDINGS_FILE = "closed_holdings.txt"
MAX_PRICE_ATTEMPTS = 3
ROLLING_HISTORY_DAYS = 90
SNAP_WINDOW_DAYS = 10
# An untraded Yahoo bar more than 20% from both neighbours is dropped (#83)
UNTRADED_SPIKE_RATIO = 1.2
# A close that moves more than this percentage from the close before it is
# held back until a later close confirms it (the newest-bar guard); 0 is off
PRICE_GUARD_MAX_MOVE_PCT = 20


LINE_ENDING = "\n"


def utc_now(now=None):
    """Return `now`, or the current time in UTC when it is None.

    The one place the module reads the clock: every step takes a `now=None`
    parameter and resolves it here, so a caller (main(), a test) can fix the
    instant a whole run is judged by.
    """
    return now or datetime.datetime.now(datetime.timezone.utc)


# ===========================================================================
# Storage helpers
# ===========================================================================


@contextlib.contextmanager
def open_for_write(path, **kwargs):
    """Open a file for writing with LF line endings on every platform.

    The text goes to a temporary file beside `path`, renamed over it when the
    block ends, so a reader sees the old file or the new one and never part
    of either. A block that raises leaves the old file as it was.

    Text mode would otherwise translate to CRLF on Windows. Combined with
    git's autocrlf normalising to LF on staging while a Linux runner stores
    CRLF as-is, that made every data file flip on each handover between a
    local commit and a scheduled run.
    """
    temporary = f"{path}.tmp"
    try:
        with open(temporary, "w", newline=LINE_ENDING, **kwargs) as file:
            yield file
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temporary)
        raise


def csv_writer(file):
    """A csv.writer that uses LF; the module default is CRLF everywhere."""
    return csv.writer(file, lineterminator=LINE_ENDING)


def read_keyed_csv(path, header, key, row=list):
    """Read a stored CSV as `{key(row): row}`; a missing file is empty.

    Every row is padded or truncated to the header's width, so a legacy row
    that lacks a trailing column still reads and a damaged one cannot stop
    the run. `row` builds the stored value from that padded list of fields (a
    list by default; a NamedTuple's `_make` gives typed rows), and `key` maps
    the built row to its dict key; a row it maps to `None` is skipped. Rows
    keep the file's order.
    """
    if not os.path.isfile(path):
        return {}

    width = len(header)
    rows = {}
    with open(path, mode="r", newline="") as file:
        reader = csv.reader(file)
        next(reader, None)  # Skip header
        for fields in reader:
            stored = row((fields + [""] * width)[:width])
            row_key = key(stored)
            if row_key is not None:
                rows[row_key] = stored
    return rows


def write_sorted_csv(path, header, rows, key):
    """Write `rows` under `header`, sorted by `key`, with LF line endings.

    Creates the directory. Sorting makes repeated runs byte-identical and
    keeps the daily diffs readable.

    Returns:
        The rows as written, in order.
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)

    ordered = sorted(rows, key=key)
    with open_for_write(path) as file:
        writer = csv_writer(file)
        writer.writerow(header)
        writer.writerows(ordered)
    return ordered


# ===========================================================================
# Models
# ===========================================================================


class Quote(NamedTuple):
    """A single dated price as reported by a source."""

    date: str  # ISO YYYY-MM-DD, the price date reported by the source
    price: str  # as quoted, thousands separators removed, no float noise
    currency: str  # "GBP", "GBp", "USD", "HKD"; "" when the source gives none


def format_yahoo_price(value):
    """Format a Yahoo bar value without losing or inventing precision.

    Yahoo daily bars are float32. Widening them to Python floats introduces
    artefacts (124.87 arrives as 124.87000274658203), so rounding to a fixed
    number of decimals would store that noise, while a significant-digit
    format would discard real precision (126530.25 -> 126530.2).

    The shortest string that round-trips as float32 recovers exactly what the
    source published.
    """
    text = str(np.float32(value))
    return text[:-2] if text.endswith(".0") else text


class ScrapeResults(list):
    """Scrape results with non-price failure metadata.

    `carried` holds rows for funds that could not be fetched at all. They are
    reported as the latest known price but are deliberately kept out of
    history: writing them there would invent a price for a date the source
    never published.

    `latest` holds one row per published identifier for its
    latest_<id>.price file, which write_results writes: the newest quote, a
    newer stored row, or the carried row.

    `held` holds the HeldClose of each close the newest-bar guard kept out
    of the files; they are Attention lines, not failures.
    """

    def __init__(self, rows=None, failures=None, carried=None, latest=None):
        super().__init__(rows or [])
        self.failures = failures or []
        self.carried = carried or []
        self.latest = latest or []
        self.held = []


# ===========================================================================
# Configuration files
# ===========================================================================


# GF stood for Google Finance, which the project scraped for about eleven
# minutes on 2025-10-19 before replacing it with the Yahoo API. It has meant
# Yahoo ever since, so it is kept only as a deprecated spelling of YA.
SOURCE_ALIASES = {"GF": "YA"}


# The scraping sources retired in 2026-11 (#97). A configuration line naming
# one is an error rather than an alias: reusing YH for the API would silently
# change which handler a stale line selects, which is why the rename chose YA.
RETIRED_SOURCES = {"YH": "Yahoo Finance scraping", "MS": "Morningstar scraping"}


def canonical_source(code, line_number=None):
    """Return the current name for a source code, warning on a deprecated one.

    Canonicalising at the parser means every other call site knows exactly one
    spelling, rather than each having to remember the alias. A retired code
    (RETIRED_SOURCES) passes through unchanged; the configuration readers
    reject it, naming the line.
    """
    upper = code.upper()
    canonical = SOURCE_ALIASES.get(upper)
    if canonical is None:
        return upper

    where = f" on line {line_number}" if line_number else ""
    log.warning(
        f"source code {upper!r}{where} is deprecated; use "
        f"{canonical!r} (Yahoo API). {upper!r} named Google Finance, which "
        f"this project no longer uses."
    )
    return canonical


def config_lines(filename, label):
    """Yield (number, fields, error) for each entry line of a configuration file.

    The five configuration files share one grammar: an entry a line, fields
    separated by commas and stripped, blank lines and `#` comments (whole-line
    or trailing) ignored. `number` counts every line of the file, so an error
    names the line an editor shows; `error(message)` is the ValueError for
    that line with the file's own prefix, which the readers' tests assert on.
    Each reader keeps its own field validation.
    """
    with open(filename, "r") as f:
        for number, raw_line in enumerate(f, start=1):
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue

            def error(message, number=number):
                return ValueError(f"{label} line {number}: {message}")

            yield number, [field.strip() for field in line.split(",")], error


def first_use(seen, noun, value, number, error):
    """Record `value` as first used on line `number`, or raise if it repeats."""
    if value in seen:
        raise error(f"{noun} {value!r} already used on line {seen[value]}")
    seen[value] = number


def configured_source(code, number, error):
    """Return the canonical source of a configuration line, rejecting a retired one."""
    source = canonical_source(code, number)
    if source in RETIRED_SOURCES:
        raise error(f"source {code!r} ({RETIRED_SOURCES[source]}) was retired")
    return source


class FundSpec(NamedTuple):
    """One configured instrument.

    A fund is fetched using `lookup_id` but published under every identifier
    in `publish_ids`, so a fund can move to a better source without stranding
    the history recorded under its previous identifier.
    """

    source: str
    lookup_id: str
    aliases: tuple = ()

    @property
    def publish_ids(self):
        """Identifiers this fund is written out under, lookup id first."""
        return (self.lookup_id,) + tuple(self.aliases)


def read_fund_specs(filename):
    """Read instrument configuration from a funds file.

    Each line is `<source>,<lookup_id>[,<alias>[;<alias>...]]`. Blank lines and
    `#` comments are ignored, including trailing comments, which the docs have
    always shown but the parser previously folded into the identifier.

    Raises:
        ValueError: naming the offending line, for malformed lines, empty or
            self-referencing aliases, and identifiers repeated anywhere in the
            file. Validating up front means a bad config fails before any
            network call rather than half way through a run.
    """
    specs = []
    seen = {}
    for number, fields, error in config_lines(filename, "funds file"):
        if len(fields) < 2 or not fields[0] or not fields[1]:
            raise error(
                "expected '<source>,<identifier>[,<alias>]', got "
                f"{','.join(fields)!r}"
            )

        source = configured_source(fields[0], number, error)
        lookup_id = fields[1]
        aliases = []
        if len(fields) > 2 and fields[2]:
            aliases = [alias.strip() for alias in fields[2].split(";")]
        elif len(fields) > 2:
            raise error(
                "alias field is empty; remove the trailing comma if the fund "
                "has no alias"
            )

        for alias in aliases:
            if not alias:
                raise error(f"empty alias in {fields[2]!r}")
            if alias == lookup_id:
                raise error(f"alias {alias!r} repeats its own identifier")

        spec = FundSpec(source, lookup_id, tuple(aliases))
        for identifier in spec.publish_ids:
            first_use(seen, "identifier", identifier, number, error)
        specs.append(spec)

    return specs


class ClosedHolding(NamedTuple):
    """One instrument imported once and then left alone.

    A closed holding is no longer priced daily, so it is configured apart from
    funds.txt: the daily run reads only that file and can never pick up a fund
    that stopped trading. `identifier` is what the history is published under
    and `lookup_id` is what the source is asked for; for these they differ,
    because a SEDOL outlives the ticker its fund traded under.
    """

    identifier: str
    source: str
    lookup_id: str
    currency: str
    start: str
    end: str


def read_closed_holdings(filename=None):
    """Read one-off import configuration.

    Each line is `<identifier>,<source>,<lookup_id>,<currency>,<start>,<end>`,
    with `#` comments and blank lines ignored.

    The currency is configured rather than taken from the source, so the
    import can check the two agree. That check exists because FT's ISIN lookup
    silently resolved one of these funds to its German EUR listing and
    returned a full window of plausible quotes for a holding priced in USD.

    Raises:
        ValueError: naming the offending line, for malformed lines, unparseable
            or reversed dates, and repeated identifiers.
    """
    if filename is None:
        filename = CLOSED_HOLDINGS_FILE

    holdings = []
    seen = {}
    for number, fields, error in config_lines(filename, "closed holdings"):
        if len(fields) != 6 or not all(fields):
            raise error(
                "expected '<identifier>,<source>,<lookup_id>,<currency>,"
                f"<start>,<end>', got {','.join(fields)!r}"
            )

        identifier, source, lookup_id, currency, start, end = fields
        source = configured_source(source, number, error)
        for label, value in (("start", start), ("end", end)):
            try:
                datetime.date.fromisoformat(value)
            except ValueError:
                raise error(
                    f"{label} date {value!r} is not a valid YYYY-MM-DD date"
                ) from None
        if end < start:
            raise error(f"end {end!r} is before start {start!r}")

        first_use(seen, "identifier", identifier, number, error)
        holdings.append(
            ClosedHolding(identifier, source, lookup_id, currency, start, end)
        )

    return holdings


DISTRIBUTIONS_FILE = "distributions.txt"


# Payments a year for each frequency a distributions.txt line may name.
DISTRIBUTION_FREQUENCIES = {"monthly": 12, "quarterly": 4, "semiannual": 2, "annual": 1}
MAX_PAY_OFFSET_DAYS = 365


class Distribution(NamedTuple):
    """One instrument's hand-kept distribution schedule (SPEC-010).

    For instruments no source covers, such as the FT-sourced OEICs, whose
    ex-dividend and payment dates are fixed by the fund. `xd_dates` are
    (month, day) pairs in calendar order and `amounts` holds one entry per
    date, in the same order, "" where the amount is not known.
    """

    identifier: str
    frequency: str
    xd_dates: tuple
    pay_offset_days: int
    amounts: tuple
    as_of: str  # "" when the amounts carry no date


def parse_xd_date(text):
    """Return (month, day) for an `MM-DD` text, or None when it is not one.

    Validated against a leap year so 02-29 is accepted; a common year clamps
    it to 28 February when the date is turned into a real one.
    """
    if not re.match(r"^\d{2}-\d{2}$", text):
        return None
    month, day = int(text[:2]), int(text[3:])
    try:
        datetime.date(2000, month, day)
    except ValueError:
        return None
    return month, day


def read_distributions(filename=None, known_identifiers=None):
    """Read hand-kept distribution schedules.

    Each line is
    `<identifier>,<frequency>,<xd-dates>,<pay-offset-days>[,<last-amounts>[,<as-of>]]`
    with `#` comments and blank lines ignored; see specs/010-dividends/spec.md
    for the field rules. A missing file means no entries, so the file is
    optional like fx_pairs.txt.

    Args:
        filename: Path to read (default: DISTRIBUTIONS_FILE)
        known_identifiers: Identifiers a line may name (funds.txt and
            closed_holdings.txt); None skips that check

    Raises:
        ValueError: naming the offending line, before any network call.
    """
    if filename is None:
        filename = DISTRIBUTIONS_FILE

    if not os.path.isfile(filename):
        return []

    distributions = []
    seen = {}
    for number, fields, error in config_lines(filename, "distributions file"):
        if len(fields) not in (4, 5, 6) or not fields[0]:
            raise error(
                "expected '<identifier>,<frequency>,<xd-dates>,"
                "<pay-offset-days>[,<last-amounts>[,<as-of>]]', got "
                f"{','.join(fields)!r}"
            )

        identifier, frequency = fields[0], fields[1].lower()
        if frequency not in DISTRIBUTION_FREQUENCIES:
            raise error(
                f"frequency {fields[1]!r} is not one of "
                f"{', '.join(DISTRIBUTION_FREQUENCIES)}"
            )

        xd_dates = []
        for text in fields[2].split(";"):
            parsed = parse_xd_date(text.strip())
            if parsed is None:
                raise error(f"ex-date {text.strip()!r} is not a valid MM-DD date")
            if parsed in xd_dates:
                raise error(f"ex-date {text.strip()!r} repeats")
            xd_dates.append(parsed)
        expected = DISTRIBUTION_FREQUENCIES[frequency]
        if len(xd_dates) != expected:
            raise error(
                f"{frequency} needs {expected} ex-date(s) but "
                f"{len(xd_dates)} ex-dates were given"
            )

        offset_text = fields[3]
        if (
            not re.match(r"^[0-9]{1,4}$", offset_text)
            or int(offset_text) > MAX_PAY_OFFSET_DAYS
        ):
            raise error(
                f"pay offset {offset_text!r} must be a whole number of days "
                f"from 0 to {MAX_PAY_OFFSET_DAYS}"
            )

        amounts = [""] * len(xd_dates)
        if len(fields) > 4:
            if not fields[4]:
                raise error(
                    "amounts field is empty; remove the trailing comma if "
                    "no amounts are known"
                )
            texts = [text.strip() for text in fields[4].split(";")]
            if len(texts) != len(xd_dates):
                raise error(
                    f"{len(texts)} amounts given for {len(xd_dates)} ex-date(s)"
                )
            for text in texts:
                if not text:
                    continue
                try:
                    value = decimal.Decimal(text)
                except decimal.InvalidOperation:
                    value = None
                if value is None or not value.is_finite() or value <= 0:
                    raise error(f"amount {text!r} is not a positive decimal")
            amounts = texts

        as_of = ""
        if len(fields) > 5:
            as_of = fields[5]
            try:
                datetime.date.fromisoformat(as_of)
            except ValueError:
                raise error(f"as-of date {as_of!r} is not a valid YYYY-MM-DD date")

        if known_identifiers is not None and identifier not in known_identifiers:
            raise error(
                f"identifier {identifier!r} is in neither funds.txt nor "
                f"closed_holdings.txt"
            )
        first_use(seen, "identifier", identifier, number, error)

        order = sorted(range(len(xd_dates)), key=lambda i: xd_dates[i])
        distributions.append(
            Distribution(
                identifier,
                frequency,
                tuple(xd_dates[i] for i in order),
                int(offset_text),
                tuple(amounts[i] for i in order),
                as_of,
            )
        )

    return distributions


def as_fund_spec(entry):
    """Accept a FundSpec or a plain (source, identifier) pair.

    Also canonicalises the source code, so a spec built in code rather than
    parsed from funds.txt cannot smuggle a deprecated spelling past the
    dispatch points. Silent here: the parser already warns for file config.
    """
    if isinstance(entry, FundSpec):
        source, lookup_id, aliases = entry.source, entry.lookup_id, entry.aliases
    else:
        source, lookup_id = entry
        aliases = ()
    return FundSpec(SOURCE_ALIASES.get(source.upper(), source), lookup_id, aliases)


class Universe(NamedTuple):
    """The configured instruments and their identifiers, mapped once per run.

    An instrument is fetched under its lookup id and published under every
    identifier in its spec's `publish_ids`; `lookup_of` maps each published
    identifier to the lookup id, and `publish_ids_of` each lookup id back to
    the identifiers, lookup id first.
    """

    specs: tuple  # canonical FundSpec instances, in configuration order
    lookup_of: dict
    publish_ids_of: dict
    all_identifiers: frozenset

    @classmethod
    def from_specs(cls, specs):
        """Build the map from FundSpec instances (or (source, id) pairs)."""
        specs = tuple(as_fund_spec(entry) for entry in specs)
        lookup_of = {
            identifier: spec.lookup_id
            for spec in specs
            for identifier in spec.publish_ids
        }
        publish_ids_of = {spec.lookup_id: spec.publish_ids for spec in specs}
        return cls(specs, lookup_of, publish_ids_of, frozenset(lookup_of))

    def published(self, identifier):
        """Return every identifier the instrument behind `identifier` publishes.

        A line in distributions.txt may use the lookup id or an alias; either
        way the rows go out under all of them. An identifier funds.txt does
        not publish (a closed holding) has only itself.
        """
        lookup_id = self.lookup_of.get(identifier)
        if lookup_id is None:
            return (identifier,)
        return self.publish_ids_of[lookup_id]


def configured_identifiers(universe, closed_file=None):
    """Return every identifier a distributions.txt line may name.

    The identifiers funds.txt publishes under (lookup ids and aliases) and the
    identifiers of closed_holdings.txt, which may have past dividends of their
    own. A missing closed-holdings file adds nothing.
    """
    if closed_file is None:
        closed_file = CLOSED_HOLDINGS_FILE

    identifiers = set(universe.all_identifiers)
    if os.path.isfile(closed_file):
        identifiers.update(h.identifier for h in read_closed_holdings(closed_file))
    return identifiers


FX_PAIRS_FILE = "fx_pairs.txt"


def read_fx_pairs(filename=None):
    """Read currency pairs to snap from a pairs file.

    One six-letter pair per line, e.g. `USDGBP`, meaning GBP per 1 USD. Blank
    lines and `#` comments are ignored. A missing file returns no pairs, so FX
    is optional rather than required.

    The slash spelling is deliberately rejected: by market convention
    `GBP/NZD` means NZD per GBP, the inverse of what these rates are for, and
    accepting it would store plausible but wrong values.

    Raises:
        ValueError: naming the line, for a malformed or repeated pair.
    """
    if filename is None:
        filename = FX_PAIRS_FILE

    if not os.path.isfile(filename):
        return []

    pairs = []
    seen = {}
    for number, fields, error in config_lines(filename, "fx pairs file"):
        pair = ",".join(fields)
        if not re.match(r"^[A-Z]{6}$", pair):
            raise error(
                "expected six uppercase letters such as 'USDGBP' (GBP per 1 USD), "
                f"got {pair!r}"
            )
        first_use(seen, "pair", pair, number, error)
        pairs.append(pair)

    return pairs


DIVIDEND_SOURCES_FILE = "dividend_sources.txt"


# What each code's source-id must look like, and how the error names it.
DIVIDEND_SOURCE_ID_RULES = {
    "IS": (
        r"[1-9][0-9]{0,8}",
        "the product id from the fund's URL (1 to 9 digits)",
    ),
    "IV": (r"[0-9A-Z]{9}", "the fund's CUSIP (9 capitals or digits)"),
    "SS": (r"[A-Z]{2}[0-9A-Z]{9}[0-9]", "the fund's ISIN (12 characters)"),
    "Q4": (
        r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}/[A-Z]{4}",
        "the investor-relations host/MIC (ir.example.com/XNYS)",
    ),
    "ET": (
        r"[1-9][0-9]{0,4}",
        "the HK code without leading zeros (1 to 5 digits)",
    ),
}


class DividendSource(NamedTuple):
    """One instrument's issuer source for dividend dates (SPEC-011).

    `source_id` is the issuer's own id for the instrument: for IS (iShares
    UK) the product id in the fund page's URL, for IV (Invesco) the CUSIP, for
    SS (SSGA) the ISIN, for Q4 (Q4 Inc) the IR host and exchange MIC, for ET
    (etnet) the HK stock code. See DIVIDEND_SOURCE_ID_RULES.
    """

    identifier: str
    source: str
    source_id: str


def read_dividend_sources(filename=None, universe=None):
    """Read the issuer sources of dividend dates.

    Each line is `<identifier>,<source>,<source-id>` with `#` comments and
    blank lines ignored; see specs/011-pay-dates/spec.md. A missing file means
    no entries, so the file is optional like distributions.txt.

    Args:
        filename: Path to read (default: DIVIDEND_SOURCES_FILE)
        universe: The funds.txt instruments as a Universe; a line may name any
            identifier they publish, and two lines may not name one
            instrument. None skips those checks

    Raises:
        ValueError: naming the offending line, before any network call.
    """
    if filename is None:
        filename = DIVIDEND_SOURCES_FILE

    if not os.path.isfile(filename):
        return []

    instrument_of = None if universe is None else universe.lookup_of

    sources = []
    seen = {}
    instruments = {}
    for number, fields, error in config_lines(filename, "dividend sources file"):
        if len(fields) != 3 or not fields[0]:
            raise error(
                "expected '<identifier>,<source>,<source-id>', got "
                f"{','.join(fields)!r}"
            )

        identifier, source, source_id = fields[0], fields[1].upper(), fields[2]
        if source not in DIVIDEND_SOURCE_CODES:
            raise error(
                f"source {fields[1]!r} is not one of "
                f"{', '.join(DIVIDEND_SOURCE_CODES)}"
            )
        pattern, meaning = DIVIDEND_SOURCE_ID_RULES[source]
        if not re.fullmatch(pattern, source_id):
            raise error(f"source id {source_id!r} must be {meaning}")
        if instrument_of is not None and identifier not in instrument_of:
            raise error(f"identifier {identifier!r} is not published by funds.txt")
        first_use(seen, "identifier", identifier, number, error)
        if instrument_of is not None:
            instrument = instrument_of[identifier]
            if instrument in instruments:
                raise error(
                    f"{identifier!r} is the same instrument as line "
                    f"{instruments[instrument]}"
                )
            instruments[instrument] = number

        sources.append(DividendSource(identifier, source, source_id))

    return sources


# ===========================================================================
# HTTP
# ===========================================================================


# Every plain HTTP fetch shares one timeout, one browser identity and one call.
HTTP_TIMEOUT = 30


# A bare "Mozilla/5.0" is refused with a 403 by investing.com; the endpoints
# that look at the header want a realistic browser string.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def http_get(url, *, headers=None, timeout=HTTP_TIMEOUT):
    """GET `url` and return the response, raising on an HTTP error status.

    Transport and status errors propagate so fetch_with_retries can retry
    them. Calls requests.get, which the tests patch.
    """
    response = requests.get(url, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response


# ===========================================================================
# Yahoo prices
# ===========================================================================


def fetch_yahoo_quotes(symbol, start, end=None, now=None):
    """Fetch dated daily quotes for a symbol from Yahoo Finance.

    Uses daily bars rather than the summary endpoint: the summary carries no
    price date and is stale for mutual funds (0P00000YAN reported 192.23 while
    the latest bar was 192.43).

    Args:
        symbol: Yahoo ticker (e.g. "IDTG.L", "0P00000YAN")
        start: Inclusive ISO start date
        end: Exclusive ISO end date, or None for up to the latest bar
        now: Aware datetime to judge whether the newest bar's session is
            over (default: the current time)

    Returns:
        list[Quote], oldest first

    Raises:
        Exception: transport and API errors propagate so fetch_with_retries
            can retry them
    """
    ticker = yf.Ticker(symbol)
    # auto_adjust=False keeps Close as the price actually quoted that day;
    # adjusted values would not match prices snapped at the time.
    history = ticker.history(start=start, end=end, auto_adjust=False)

    currency = ticker_currency(ticker)

    bars = list(history["Close"].items()) if len(history) else []
    volumes = history["Volume"].tolist() if "Volume" in history else [None] * len(bars)
    priced = []
    for index, (timestamp, close) in enumerate(bars):
        if close is None or (isinstance(close, float) and math.isnan(close)):
            # Yahoo sometimes returns the newest daily bar with a null close
            # for hours after the session ended (London ETFs on 2026-10-10)
            # while the chart metadata still carries the day's closing price.
            # Dropping the bar would leave the previous day as the newest
            # quote, so the finished session's price stands in for it.
            close = None
            if index == len(bars) - 1:
                close = closing_price_from_metadata(ticker, timestamp.date())
            if close is None:
                continue
        elif index == len(bars) - 1 and session_still_open(
            ticker, timestamp.date(), now
        ):
            log.warning(
                f"{symbol} {timestamp.date()}: session still open, "
                f"intraday price {format_yahoo_price(close)} not stored"
            )
            continue
        priced.append((timestamp, close, volumes[index]))

    if currency == "GBp":
        priced = pence_from_pound_quoted_bars(symbol, priced)

    quotes = []
    for index, (timestamp, close, volume) in enumerate(priced):
        if 0 < index < len(priced) - 1 and is_untraded_spike(
            close, volume, priced[index - 1][1], priced[index + 1][1]
        ):
            log.warning(
                f"{symbol} {timestamp.date()}: dropped untraded close "
                f"{format_yahoo_price(close)}, far from both neighbouring closes"
            )
            continue
        quotes.append(
            Quote(timestamp.date().isoformat(), format_yahoo_price(close), currency)
        )
    return quotes


def pence_from_pound_quoted_bars(symbol, priced):
    """Return a GBp line's bars with any quoted in pounds rescaled to pence.

    Yahoo served WDGA.L's first months partly in pounds: 30.2275 for the
    3022.75p the FT reports, in runs of up to eleven sessions, some traded.
    Neighbouring bars cannot judge a run, so each bar is compared with the
    median of the fetched bars instead; a bar more than QUOTING_UNIT_FACTOR
    below it is in pounds. Its published digits are shifted, not multiplied
    as a float, so 30.2275 becomes exactly 3022.75.
    """
    if not priced:
        return priced
    median = statistics.median(close for _, close, _ in priced)
    rescaled = []
    for timestamp, close, volume in priced:
        if close > 0 and median / close > QUOTING_UNIT_FACTOR:
            pence = float(decimal.Decimal(format_yahoo_price(close)).scaleb(2))
            log.warning(
                f"{symbol} {timestamp.date()}: close {format_yahoo_price(close)} "
                f"quoted in pounds, stored as {format_yahoo_price(pence)}p"
            )
            close = pence
        rescaled.append((timestamp, close, volume))
    return rescaled


def is_untraded_spike(close, volume, previous, following):
    """Return True when a bar is an isolated, untraded outlier (#83).

    Yahoo occasionally fills a London line's bar with another listing's price:
    SWDA.L on 2025-10-24 carried its USD line's 128.64 as 12837.81p, between
    9564p and 9720p, with zero volume. Such a bar sits far from the bars on
    both sides, in the same direction. A real move either traded or persists
    into the next bar; funds report no volume at all, so zero volume alone
    proves nothing.
    """
    if volume != 0:
        return False
    rises = close > previous * UNTRADED_SPIKE_RATIO
    rises = rises and close > following * UNTRADED_SPIKE_RATIO
    falls = close * UNTRADED_SPIKE_RATIO < previous
    falls = falls and close * UNTRADED_SPIKE_RATIO < following
    return rises or falls


def session_still_open(ticker, bar_date, now=None):
    """Return True when `bar_date`'s regular session has not ended yet (#84).

    Yahoo serves the running session's bar with the latest trade as its
    close, so a run during market hours would store an intraday price as the
    day's close. Unusable metadata gives False: the bar is kept, as it always
    was, rather than losing a price that is probably final.
    """
    now = utc_now(now)
    try:
        meta = ticker.get_history_metadata()
        session_end = meta["currentTradingPeriod"]["regular"]["end"]
        return session_end.date() == bar_date and now < session_end
    except Exception:
        return False


def closing_price_from_metadata(ticker, bar_date):
    """Return the finished session's price for `bar_date`, or None.

    Only a price that is provably that day's close is returned: it must have
    traded on `bar_date` (exchange time) and the regular session must be over,
    so an intraday price is never stored as a close. Any missing or malformed
    field gives None, which leaves the bar dropped as before.
    """
    try:
        meta = ticker.get_history_metadata()
        price = float(meta["regularMarketPrice"])
        traded = meta["regularMarketTime"]
        session_end = meta["currentTradingPeriod"]["regular"]["end"]
        if not math.isfinite(price) or price <= 0:
            return None
        if traded.date() != bar_date:
            return None
        if session_end.date() <= bar_date and traded < session_end:
            return None
        return price
    except Exception:
        return None


# ===========================================================================
# Financial Times
# ===========================================================================


FT_HISTORICAL_PAGE = "https://markets.ft.com/data/funds/tearsheet/historical?s={isin}"
FT_HISTORICAL_AJAX = (
    "https://markets.ft.com/data/equities/ajax/get-historical-prices"
    "?startDate={start}&endDate={end}&symbol={xid}"
)


# FT's dated endpoint returns a provisional row for the current day that moves
# until the evening (#84), and carries no session times to judge it by. A row
# is stored only once the US close on its own date has passed, which the
# 22:10 UTC run is after all year round.
FT_SETTLED_ZONE = ZoneInfo("America/New_York")
FT_SETTLED_HOUR = 16


def ft_row_settled(price_date, now=None):
    """Return True once 16:00 New York on `price_date` has passed (#84)."""
    now = utc_now(now)
    cut = datetime.datetime.combine(
        price_date, datetime.time(FT_SETTLED_HOUR), tzinfo=FT_SETTLED_ZONE
    )
    return now >= cut


def fetch_ft_quotes(isin, start, end=None, now=None):
    """Fetch dated daily quotes for a fund from Financial Times.

    Uses the historical-prices endpoint rather than scraping the summary
    page, so quotes carry the price date FT reports. Two plain HTTP requests,
    no browser: the first resolves FT's internal numeric id for the fund, the
    second returns the rows.

    Args:
        isin: Fund ISIN as used in funds.txt, or an explicit FT symbol such
            as "SEAL:LSE:GBX". Prefer the symbol for anything exchange-listed:
            an ISIN lookup lets FT choose the listing, and it has resolved an
            LSE USD holding to its German EUR line.
        start: Inclusive ISO start date
        end: Inclusive ISO end date, or None for now's date
        now: Aware datetime to judge whether a row's day is over (default:
            the current time)

    Returns:
        list[Quote], oldest first. Empty when every row is still
        provisional, which is not an error: the scraping fallback would
        store the same provisional price.

    Raises:
        ValueError: the internal id could not be found, or no rows were
            returned. Callers fall back to scraping the summary page.
    """
    now = utc_now(now)
    end = end or now.date().isoformat()

    page = http_get(FT_HISTORICAL_PAGE.format(isin=isin))

    ids = re.findall(r"&quot;symbol&quot;:&quot;(\d+)&quot;", page.text)
    if not ids:
        raise ValueError(f"FT internal id not found for {isin}")

    currency_match = re.search(r"Price \(([A-Za-z]{3})\)", page.text)
    currency = currency_match.group(1) if currency_match else ""

    response = http_get(
        FT_HISTORICAL_AJAX.format(
            start=start.replace("-", "/"), end=end.replace("-", "/"), xid=ids[0]
        )
    )

    quotes = []
    held_back = False
    for row in re.findall(r"<tr>(.*?)</tr>", response.json().get("html", ""), re.S):
        date_match = re.search(
            r"<span[^>]*>([A-Za-z]+, [A-Za-z]+ \d{1,2}, \d{4})</span>", row
        )
        # Only Open/High/Low/Close are plain cells; the date and volume cells
        # wrap their contents in spans.
        cells = re.findall(r"<td[^>]*>([^<]*)</td>", row)
        if not date_match or len(cells) < 4:
            continue
        price_date = datetime.datetime.strptime(
            date_match.group(1), "%A, %B %d, %Y"
        ).date()
        # FT prices are text; keep the digits exactly as published.
        price = normalise_price(cells[3].strip())
        if not ft_row_settled(price_date, now):
            log.warning(
                f"{isin} {price_date}: day not over in New York, "
                f"provisional price {price} not stored"
            )
            held_back = True
            continue
        quotes.append(Quote(price_date.isoformat(), price, currency))

    if not quotes and not held_back:
        raise ValueError(f"FT returned no historical rows for {isin}")

    quotes.sort(key=lambda quote: quote.date)
    return quotes


def scrape_price_with_common_settings(page, url, selector):
    """Scrape price using common settings for all sources."""
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/115.0.0.0 Safari/537.36"
    )
    page.context.set_extra_http_headers({"User-Agent": user_agent})
    page.goto(url, timeout=30000, wait_until="domcontentloaded")
    page.wait_for_selector(selector, timeout=60000)
    return page.locator(selector).first.text_content().strip()


class LazyBrowser:
    """Start Playwright only if a fund actually needs scraping.

    Most sources are now plain HTTP, so launching Chromium up front wastes
    seconds on every run. The browser starts on first use and is reused.
    Playwright is imported then too, so a run that never scrapes does not
    need it installed.
    """

    def __init__(self):
        self._context_manager = None
        self._browser = None
        self._page = None

    def page(self):
        if self._page is None:
            from playwright.sync_api import sync_playwright

            self._context_manager = sync_playwright()
            playwright = self._context_manager.__enter__()
            self._browser = playwright.chromium.launch(headless=True)
            self._page = self._browser.new_context().new_page()
        return self._page

    def close(self):
        if self._browser is not None:
            self._browser.close()
        if self._context_manager is not None:
            self._context_manager.__exit__(None, None, None)


# ===========================================================================
# investing.com
# ===========================================================================


INVESTING_HISTORICAL_URL = (
    "https://api.investing.com/api/financialdata/historical/{pair_id}"
    "?start-date={start}&end-date={end}&time-frame=Daily&add-missing-rows=false"
)
INVESTING_HEADERS = {
    "User-Agent": BROWSER_USER_AGENT,
    "domain-id": "uk",
    "Accept": "application/json",
}


def fetch_investing_quotes(pair_id, start, end=None, now=None):
    """Fetch dated daily closes for a delisted line from investing.com.

    Used for a fund that was liquidated and has since disappeared from Yahoo
    and FT entirely. justETF still carries it, but serves a converted and
    rounded series that measured a median 1.6% away from the real closes when
    checked against a fund both sources cover, so it is not a substitute.

    Args:
        pair_id: investing.com's internal numeric id for the listing
        start: Inclusive ISO start date
        end: Inclusive ISO end date, or None for now's date
        now: Aware datetime whose date an open end stands for (default: the
            current time)

    Returns:
        list[Quote], oldest first, with no currency: the endpoint does not
        report one, so the caller supplies it from configuration.

    Raises:
        ValueError: no usable rows were returned for the window.
    """
    now = utc_now(now)
    end = end or now.date().isoformat()

    response = http_get(
        INVESTING_HISTORICAL_URL.format(pair_id=pair_id, start=start, end=end),
        headers=INVESTING_HEADERS,
    )

    quotes = []
    # A window after the fund stopped publishing comes back with "data"
    # present but null, which is no rows rather than a crash.
    for row in response.json().get("data") or []:
        date_text = str(row.get("rowDateTimestamp", ""))[:10]
        raw = str(row.get("last_closeRaw", "")).strip()
        if not date_text:
            continue
        try:
            # The endpoint stores float32, same as Yahoo, so the raw value
            # carries the usual noise. Round-tripping it keeps a genuine half
            # penny that the displayed two decimals would round away.
            price = format_yahoo_price(float(raw))
        except ValueError:
            continue
        quotes.append(Quote(date_text, price, ""))

    quotes.sort(key=lambda quote: quote.date)

    if not quotes:
        raise ValueError(f"investing.com returned no rows for {pair_id}")

    return quotes


# ===========================================================================
# Prices: dispatch, retries and the daily scrape
# ===========================================================================


# The FT fallback: when the dated endpoint fails, the fund's summary page is
# scraped for its current price (undated, no currency). The only scraping left
# after the YH and MS scrapers were removed in #110.
FT_SUMMARY_PAGE = "https://markets.ft.com/data/funds/tearsheet/summary?s={isin}"
FT_SUMMARY_SELECTOR = ".mod-ui-data-list__value"


def is_error_price(price):
    """Return True when a value is an error marker, not a price."""
    return isinstance(price, str) and price.startswith("Error:")


def normalise_price(price):
    """Remove thousands separators from a price before storing it."""
    return price.replace(",", "")


def is_usable_price(price):
    """Return True when a stored value can be reused as a prior price."""
    return bool(price) and price != "N/A" and not is_error_price(price)


def fetch_with_retries(fetch_price, attempts=MAX_PRICE_ATTEMPTS):
    """Fetch a price, retrying exceptions."""
    last_error = None

    for _ in range(attempts):
        try:
            return fetch_price(), None
        except Exception as e:
            last_error = str(e)

    return None, last_error


def scrape_fund_quotes(source, lookup_id, start, end=None, browser=None, now=None):
    """Return dated quotes for one fund from its configured source.

    YA, FT and IV use dated HTTP routes. An FT failure falls back to scraping
    its summary page rather than losing the fund; that page shows only the
    current price, so the quote carries now's date and no currency. Without a
    `browser` there is no fallback and the FT error is raised. `now`
    (default: the current time) is handed to the fetchers, which judge by it
    whether a session or a day is over.

    `start` and `end` are inclusive ISO dates for every source; no end means
    up to the newest price. Yahoo's daily bars treat their end as exclusive,
    so the day after `end` is what Yahoo is asked for: a caller never
    compensates for the source.
    """
    now = utc_now(now)
    code = source.upper()

    if code == "YA":
        return fetch_yahoo_quotes(lookup_id, start, day_after(end), now=now)

    if code == "IV":
        return fetch_investing_quotes(lookup_id, start, end, now=now)

    if code == "FT":
        try:
            return fetch_ft_quotes(lookup_id, start, end, now=now)
        except Exception as error:
            log.warning(f"FT historical lookup failed for {lookup_id}: {error}")
            if browser is None:
                raise
        price = scrape_price_with_common_settings(
            browser.page(), FT_SUMMARY_PAGE.format(isin=lookup_id), FT_SUMMARY_SELECTOR
        )
        return [Quote(now.date().isoformat(), normalise_price(price), "")]

    raise ValueError(f"Unsupported source {source} for {lookup_id}")


def day_after(iso_date):
    """Return the ISO date after `iso_date`; None stays None."""
    if iso_date is None:
        return None
    return (
        datetime.date.fromisoformat(iso_date) + datetime.timedelta(days=1)
    ).isoformat()


def write_latest_price_file(identifier, price, data_dir):
    """Write a fund's single-value price file."""
    with open_for_write(os.path.join(data_dir, f"latest_{identifier}.price")) as f:
        f.write(price + "\n")


class HeldClose(NamedTuple):
    """A close the newest-bar guard kept out of the files.

    `newest` is True while no later close exists to confirm it; otherwise
    `next_date` and `next_price` are the close that did not confirm it.
    """

    fund: str
    date: str
    price: str
    previous_date: str
    previous_price: str
    newest: bool
    next_date: str = ""
    next_price: str = ""

    def attention(self):
        """Return the summary's Attention line for this close."""
        _, percent = compare_values(self.price, self.previous_price)
        head = f"**{self.fund}**: close {self.price} of {self.date}"
        move = f"{percent}% on {self.previous_price} of {self.previous_date}"
        if self.newest:
            return f"{head} held back, {move}; stored once a later close confirms it"
        return (
            f"{head} not stored, {move}, "
            f"not confirmed by {self.next_price} of {self.next_date}"
        )


def moves_beyond_limit(new_text, old_text, limit_pct):
    """Return True when `new_text` is more than `limit_pct` percent from `old_text`.

    Exact in Decimal; a value that is not a number, or an old value that is
    not positive, is no measure of a move and gives False.
    """
    try:
        new_value = decimal.Decimal(new_text)
        old_value = decimal.Decimal(old_text)
    except decimal.InvalidOperation:
        return False
    if old_value <= 0:
        return False
    return abs(new_value - old_value) * 100 > old_value * decimal.Decimal(limit_pct)


def guard_quotes(fund, quotes, previous):
    """Hold back each close that moves beyond PRICE_GUARD_MAX_MOVE_PCT.

    A close is judged against the last close kept before it (`previous`, the
    stored history's, for the first quote) and is kept only if the move is
    within the limit or the next quote confirms it by lying within the limit
    of it. So the newest close of a large move waits a day, and a one-day
    spike stays out: EWQX.L's newest bar of 2026-12-18 was another listing's
    price, 28% above the close before it. Quotes in another currency than
    the previous close are not judged.

    Args:
        fund: The lookup identifier, for the HeldClose
        quotes: The fetched Quotes, oldest first
        previous: The stored close before the first quote (anything with
            date, price and currency), or None

    Returns:
        (the quotes to store, the HeldClose of each one held back)
    """
    limit = PRICE_GUARD_MAX_MOVE_PCT
    if not limit:
        return list(quotes), []

    kept, held = [], []
    for index, quote in enumerate(quotes):
        if (
            previous is not None
            and same_currency(quote.currency, previous.currency)
            and moves_beyond_limit(quote.price, previous.price, limit)
        ):
            following = quotes[index + 1] if index + 1 < len(quotes) else None
            if following is None or moves_beyond_limit(
                following.price, quote.price, limit
            ):
                log.warning(
                    f"{fund} {quote.date}: close {quote.price} moved more than "
                    f"{limit}% from {previous.price} of {previous.date}; held back"
                )
                held.append(
                    HeldClose(
                        fund,
                        quote.date,
                        quote.price,
                        previous.date,
                        previous.price,
                        following is None,
                        following.date if following else "",
                        following.price if following else "",
                    )
                )
                continue
        kept.append(quote)
        previous = quote
    return kept, held


def same_currency(currency, other):
    """Return True unless both currencies are known and differ."""
    return not currency or not other or currency == other


def stored_close_before(history, identifiers, date):
    """Return the newest stored row of any of `identifiers` dated before `date`."""
    rows = [
        row
        for (fund, row_date), row in history.items()
        if fund in identifiers and row_date < date
    ]
    return max(rows, key=lambda row: row.date, default=None)


def collect_prices(funds, data_dir=None, now=None, use_browser=True):
    """Scrape a window of dated prices for each fund and return results.

    Writes nothing: the rows, the carried rows and the rows for each
    identifier's .price file (`results.latest`) are for write_results.

    Args:
        funds: FundSpec instances, or plain (source, identifier) pairs
        data_dir: Directory whose stored prices are the floor for "latest"
            and the fallback for a failed fund (default: DATA_DIR)
        now: Aware datetime the window runs back from and sessions are
            judged by (default: the current time)
        use_browser: False turns off the FT scraping fallback (--no-browser)
    """
    if data_dir is None:
        data_dir = DATA_DIR
    now = utc_now(now)

    results = ScrapeResults()
    start = (now.date() - datetime.timedelta(days=SNAP_WINDOW_DAYS)).isoformat()
    browser = LazyBrowser() if use_browser else None
    stored = newest_stored_rows(data_dir)
    history = read_price_history(os.path.join(data_dir, "prices_history.csv"))

    try:
        for entry in funds:
            spec = as_fund_spec(entry)
            # Fetched once on the lookup identifier, then published under every
            # identifier, so aliases cost no extra network calls.
            quotes, error = fetch_with_retries(
                lambda: scrape_fund_quotes(
                    spec.source, spec.lookup_id, start, browser=browser, now=now
                )
            )

            if error:
                # Keep reporting the fund's last known price, dated as the
                # source originally published it, rather than inventing a row
                # for today. Record the failure once for the fund, not once
                # per identifier.
                results.failures.append(f"{spec.lookup_id}: {error}")
                carry_last_known(results, spec, stored)
                continue

            if quotes:
                previous = stored_close_before(
                    history, spec.publish_ids, quotes[0].date
                )
                quotes, held = guard_quotes(spec.lookup_id, quotes, previous)
                results.held.extend(held)
                if not quotes and held:
                    # Nothing fetched may be stored, so the fund keeps
                    # reporting its stored price, as a failed fund does.
                    carry_last_known(results, spec, stored)
                    continue

            for quote in quotes:
                for identifier in spec.publish_ids:
                    results.append(PriceRow(identifier, *quote))

            latest = max(quotes, key=lambda quote: quote.date, default=None)
            if latest is not None:
                for identifier in spec.publish_ids:
                    # Never rewrite the price file from an older bar than the
                    # stored newest one (see keep_newer_stored_row).
                    results.latest.append(
                        keep_newer_stored_row(
                            identifier, PriceRow(identifier, *latest), stored
                        )
                    )
    finally:
        if browser is not None:
            browser.close()

    return results


def carry_last_known(results, spec, stored):
    """Carry a fund's newest stored row into the latest files, under its date.

    A newly introduced lookup id has nothing stored yet, while an alias may
    carry the fund's whole history. A fund with only a .price file carries
    nothing: the file holds no date.
    """
    last_known = next((stored[i] for i in spec.publish_ids if i in stored), None)
    if last_known is None:
        return
    for identifier in spec.publish_ids:
        carried = last_known._replace(fund=identifier)
        results.carried.append(carried)
        # Heal the published price file: it may still hold an error string
        # written before this behaviour existed.
        results.latest.append(carried)


# ===========================================================================
# Price storage
# ===========================================================================


class PriceRow(NamedTuple):
    """One row of the price files: a price as its source dated it.

    The row of prices_history.csv, latest_prices.csv, the rolling window and
    the --history export. Fields are the file's text.
    """

    HEADER = ["Fund", "Date", "Price", "Currency"]

    fund: str
    date: str  # ISO YYYY-MM-DD, the price date the source reports
    price: str
    currency: str  # "" for a row stored before the column existed


PRICE_HISTORY_HEADER = PriceRow.HEADER


def read_price_history(history_csv):
    """Read stored history as PriceRow keyed on (Fund, Date).

    A legacy row without a currency reads with an empty one; a row without a
    price is skipped.
    """
    return read_keyed_csv(
        history_csv,
        PriceRow.HEADER,
        lambda row: (row.fund, row.date) if row.price else None,
        row=PriceRow._make,
    )


def latest_rows_by_fund(rows):
    """Return each fund's (or pair's) row with the newest date."""
    latest = {}
    for row in rows:
        current = latest.get(row[0])
        if current is None or row[1] > current[1]:
            latest[row[0]] = row
    return latest


def newest_stored_rows(data_dir):
    """Return fund -> newest stored PriceRow.

    The floor for "latest" files: a fetch may not publish anything older.
    """
    newest = {}
    for name in ("latest_prices.csv", "prices_history.csv"):
        path = os.path.join(data_dir, name)
        if not os.path.isfile(path):
            continue
        with open(path, mode="r", newline="") as file:
            for row in csv.DictReader(file):
                fund = row.get("Fund")
                if not fund or not is_usable_price(row.get("Price")):
                    continue
                current = newest.get(fund)
                if current is None or row.get("Date", "") > current.date:
                    newest[fund] = PriceRow(
                        fund,
                        row.get("Date", ""),
                        row["Price"],
                        row.get("Currency") or "",
                    )
    return newest


def keep_newer_stored_row(fund, row, stored):
    """Return `row`, or the stored row when that one has a newer date.

    A later run can fetch an older date than an earlier one stored (Yahoo
    served no Friday close for London ETFs on 2026-10-10), and "latest" must
    never go backwards. The same date still replaces, so corrections apply.
    """
    current = stored.get(fund)
    if current is not None and current.date > row.date:
        log.warning(
            f"{fund} fetched price dated {row.date} is older than the "
            f"stored {current.date}; keeping the stored row"
        )
        return current
    return row


def write_history_csv(rows, data_dir):
    """Write prices_history.csv, sorted by date then fund.

    Split out so the closed-holding import can add to history without
    touching the files that describe the current day.

    Returns:
        The rows as written, in order.
    """
    return write_sorted_csv(
        os.path.join(data_dir, "prices_history.csv"),
        PRICE_HISTORY_HEADER,
        rows,
        key=lambda row: (row[1], row[0]),
    )


def write_history_files(rows, data_dir, latest=None, now=None):
    """Write the history, latest-price and rolling-window CSVs.

    Shared by the daily run and the backfill so both produce byte-identical
    output for the same data.

    Args:
        rows: Every PriceRow to store
        data_dir: Output directory
        latest: Optional fund -> row mapping for latest_prices.csv; computed
            from `rows` when omitted
        now: Aware datetime whose date ends the rolling window when no latest
            row has a usable date (default: the current time)
    """
    ordered = write_history_csv(rows, data_dir)

    # A caller that supplies `latest` is naming the funds it currently
    # prices, and the rolling window follows that set: a closed holding can
    # have real prices inside the last 90 days without being priced now.
    current = None if latest is None else set(latest)
    if latest is None:
        latest = latest_rows_by_fund(ordered)

    with open_for_write(os.path.join(data_dir, "latest_prices.csv")) as file:
        writer = csv_writer(file)
        writer.writerow(PRICE_HISTORY_HEADER)
        writer.writerows(latest[fund] for fund in sorted(latest))

    now = utc_now(now)
    reference_date = max((row[1] for row in latest.values()), default="")
    # A carried row is a stored row, and a stored date that does not parse
    # is tolerated per row below; tolerate it here too rather than lose the
    # whole run's output to one bad row.
    try:
        reference = datetime.date.fromisoformat(reference_date)
    except ValueError:
        reference = now.date()
    cutoff = reference - datetime.timedelta(days=ROLLING_HISTORY_DAYS - 1)

    rolling_rows = []
    for row in ordered:
        try:
            row_date = datetime.date.fromisoformat(row[1])
        except ValueError:
            continue
        if current is not None and row[0] not in current:
            continue
        if cutoff <= row_date <= reference:
            rolling_rows.append(row)

    with open_for_write(os.path.join(data_dir, "prices_history_90_days.csv")) as file:
        writer = csv_writer(file)
        writer.writerow(PRICE_HISTORY_HEADER)
        writer.writerows(rolling_rows)


def write_results(results, data_dir=None, now=None):
    """Write dated results to CSV files.

    History is keyed on (Fund, Date): an incoming row replaces an existing row
    with the same key, so corrections apply and re-runs cannot duplicate. Rows
    are sorted by date then fund, which keeps daily diffs readable and makes
    repeated runs byte-identical.

    Args:
        results: List of PriceRow rows; a
            ScrapeResults also brings its carried rows and, on `latest`, the
            rows whose latest_<id>.price files are written
        data_dir: Directory for output files (default: DATA_DIR)
        now: Aware datetime handed to write_history_files (default: the
            current time)
    """
    if data_dir is None:
        data_dir = DATA_DIR

    os.makedirs(data_dir, exist_ok=True)

    incoming = []
    for row in results:
        fund, date_text, price = row[0], row[1], row[2]
        currency = row[3] if len(row) > 3 else ""
        if is_usable_price(price):
            incoming.append(PriceRow(fund, date_text, price, currency))

    stored = newest_stored_rows(data_dir)
    history_rows = read_price_history(os.path.join(data_dir, "prices_history.csv"))
    for row in incoming:
        history_rows[(row.fund, row.date)] = row

    latest = latest_rows_by_fund(incoming)
    # A fund that could not be fetched still reports its last real price.
    for row in getattr(results, "carried", []):
        latest.setdefault(row[0], PriceRow._make(row))
    # A stale fetch must not replace a newer stored row. History is keyed
    # upsert and never loses one; this keeps the latest files, and the rolling
    # window measured from them, from stepping back as well.
    latest = {
        fund: keep_newer_stored_row(fund, row, stored) for fund, row in latest.items()
    }

    write_history_files(list(history_rows.values()), data_dir, latest=latest, now=now)

    for row in getattr(results, "latest", []):
        write_latest_price_file(row[0], row[2], data_dir)


# ===========================================================================
# FX rates
# ===========================================================================


FX_RATE_DECIMALS = 6


class FxRow(NamedTuple):
    """One row of fx_history.csv and latest_fx.csv: a day's rate for a pair.

    `rate` is GBP per one unit of the pair's foreign currency, as text at
    FX_RATE_DECIMALS places.
    """

    HEADER = ["Pair", "Date", "Rate"]

    pair: str
    date: str
    rate: str


FX_HEADER = FxRow.HEADER


# A day's FX rate is the New York close, 17:00 in New York (#80). Yahoo's daily
# FX bar is no use for this: its Close is the rate at the start of the day.
FX_CLOSE_ZONE = ZoneInfo("America/New_York")
FX_CLOSE_HOUR = 17


# Yahoo keeps hourly bars for 730 days; one day's margin keeps a request in range.
FX_HOURLY_HISTORY_DAYS = 729


def format_fx_rate(value):
    """Format a rate at a fixed 6 decimal places.

    Unlike prices, which keep the source's own precision, rates use a fixed
    width: HKDGBP is about 0.0951, where 4dp would lose roughly 0.1%.
    """
    return f"{float(value):.{FX_RATE_DECIMALS}f}"


def fetch_yahoo_hourly(symbol, start, end=None):
    """Fetch hourly bars for a symbol from Yahoo Finance.

    Yahoo serves hourly bars for the last 730 days only; a range outside that
    comes back empty.

    Args:
        symbol: Yahoo ticker (e.g. "USDGBP=X")
        start: Inclusive ISO start date
        end: Exclusive ISO end date, or None for up to the latest bar

    Returns:
        list of (bar start as an aware UTC datetime, close), oldest first. A
        bar's close is the price at the end of its hour.
    """
    history = yf.Ticker(symbol).history(
        start=start, end=end, interval="1h", auto_adjust=False
    )
    bars = []
    for timestamp, close in history["Close"].items() if len(history) else []:
        if close is None or (isinstance(close, float) and math.isnan(close)):
            continue
        bars.append(
            (
                timestamp.to_pydatetime().astimezone(datetime.timezone.utc),
                float(close),
            )
        )
    return bars


def new_york_fx_closes(bars, now=None):
    """Pick each weekday's 17:00 New York close out of hourly bars (#80).

    A day's rate is the close of the last bar that ends at or before 17:00 in
    New York that day, normally the bar starting at 16:00. New York's own clock
    is used, so the cut follows the US clock change (21:00 UTC in summer, 22:00
    UTC in winter). A day is returned only once its cut has passed, so a rate is
    never provisional and a later run gives the same value. Weekends have no
    rate: Friday evening's and Sunday's bars fall on a weekend day and are not
    used, and Monday's rate is Monday's own close.

    Args:
        bars: (bar start as an aware datetime, close) pairs, in any order
        now: The current time as an aware datetime (default: now)

    Returns:
        list of (ISO date, close), oldest first
    """
    now = utc_now(now)
    hour = datetime.timedelta(hours=1)
    best = {}
    for start, close in bars:
        end = (start + hour).astimezone(FX_CLOSE_ZONE)
        day = end.date()
        cut = datetime.datetime.combine(
            day, datetime.time(FX_CLOSE_HOUR), tzinfo=FX_CLOSE_ZONE
        )
        if end > cut:
            day += datetime.timedelta(days=1)
            cut = datetime.datetime.combine(
                day, datetime.time(FX_CLOSE_HOUR), tzinfo=FX_CLOSE_ZONE
            )
        if day.weekday() >= 5 or cut > now:
            continue
        if day not in best or end > best[day][0]:
            best[day] = (end, close)
    return [(day.isoformat(), best[day][1]) for day in sorted(best)]


def fetch_fx_quotes(pair, start, end=None, now=None):
    """Fetch dated FX rates for a pair, as GBP per 1 unit of the base currency.

    A day's rate is the 17:00 New York close from Yahoo's hourly bars (#80);
    see new_york_fx_closes(). Yahoo keeps hourly bars for 730 days, so days
    older than that come from the daily bars as before, weekends dropped. That
    daily Close is the rate at the start of the day, not its close: it is kept
    only because nothing better is available for those dates.

    Args:
        pair: Six-letter pair, e.g. "USDGBP"
        start: Inclusive ISO start date
        end: Exclusive ISO end date, or None for the latest completed day
        now: The current time as an aware datetime (default: now); the
            hourly history is measured back from its date

    Returns:
        list[Quote], oldest first, whose `currency` carries the pair name
    """
    symbol = f"{pair}=X"
    now = utc_now(now)
    today = now.date()
    hourly_from = (today - datetime.timedelta(days=FX_HOURLY_HISTORY_DAYS)).isoformat()
    quotes = []

    if start < hourly_from:
        daily_end = min(end, hourly_from) if end else hourly_from
        for quote in fetch_yahoo_quotes(symbol, start, daily_end, now=now):
            if datetime.date.fromisoformat(quote.date).weekday() >= 5:
                continue
            quotes.append(Quote(quote.date, format_fx_rate(quote.price), pair))
        start = hourly_from

    if end is None or start < end:
        for day, close in new_york_fx_closes(
            fetch_yahoo_hourly(symbol, start, end), now
        ):
            if day >= start and (end is None or day < end):
                quotes.append(Quote(day, format_fx_rate(close), pair))
    return quotes


def collect_fx_rates(pairs, data_dir=None, now=None):
    """Fetch a window of dated rates for each pair.

    Failures are isolated per pair, so one dead pair does not cost the day's
    other rates. The window runs back from `now` (default: the current
    time), which also decides whose closes have passed.

    Returns:
        ScrapeResults of FxRow
    """
    if data_dir is None:
        data_dir = DATA_DIR
    now = utc_now(now)

    os.makedirs(data_dir, exist_ok=True)
    results = ScrapeResults()
    start = (now.date() - datetime.timedelta(days=SNAP_WINDOW_DAYS)).isoformat()

    for pair in pairs:
        quotes, error = fetch_with_retries(
            lambda: fetch_fx_quotes(pair, start, now=now)
        )
        if error:
            results.failures.append(f"{pair}: {error}")
            continue
        for quote in quotes:
            results.append(FxRow(pair, quote.date, quote.price))

    return results


def read_fx_rows(fx_csv):
    """Read stored rates as FxRow keyed on (Pair, Date); rateless rows are skipped."""
    return read_keyed_csv(
        fx_csv,
        FxRow.HEADER,
        lambda row: (row.pair, row.date) if row.rate else None,
        row=FxRow._make,
    )


def write_fx_files(rows, data_dir):
    """Write the FX history and latest-rate CSVs from an authoritative row set.

    Does not merge with what is already stored, so a rebuild that removed rows
    actually removes them. write_fx_results() does the merging for the daily
    run before calling this.
    """
    ordered = write_sorted_csv(
        os.path.join(data_dir, "fx_history.csv"),
        FX_HEADER,
        rows,
        key=lambda row: (row[1], row[0]),
    )
    latest = latest_rows_by_fund(ordered)
    write_sorted_csv(
        os.path.join(data_dir, "latest_fx.csv"),
        FX_HEADER,
        latest.values(),
        key=lambda row: row[0],
    )


def write_fx_results(results, data_dir=None):
    """Write dated FX rates to CSV files.

    Keyed on (Pair, Date) and upserted, so the current day's provisional rate
    is replaced by the final one without duplicating.

    Args:
        results: List of [pair, date, rate] rows
        data_dir: Directory for output files (default: DATA_DIR)
    """
    if data_dir is None:
        data_dir = DATA_DIR

    os.makedirs(data_dir, exist_ok=True)
    fx_csv = os.path.join(data_dir, "fx_history.csv")

    stored = read_fx_rows(fx_csv)
    for row in map(FxRow._make, results):
        if row.rate:
            stored[(row.pair, row.date)] = row

    write_fx_files(list(stored.values()), data_dir)


# ===========================================================================
# Backfill and the closed-holdings import
# ===========================================================================


QUOTING_UNIT_FACTOR = 50
FT_BACKFILL_PAUSE_SECONDS = 1


class BackfillEntry(NamedTuple):
    """One identifier's line of a BackfillReport.

    `failed` describes an identifier left exactly as it was; `rebuilt` one
    whose rows from the start date were replaced by what its source reported.
    """

    identifier: str
    before: int
    deleted: int
    retained: int
    inserted: int
    first: str
    last: str
    currency: str
    status: str

    @classmethod
    def failed(cls, identifier, existing, status="failed, kept existing"):
        """The entry for an identifier whose stored keys `existing` all stay."""
        dates = [key[1] for key in existing]
        return cls(
            identifier=identifier,
            before=len(existing),
            deleted=0,
            retained=len(existing),
            inserted=0,
            first=min(dates, default="-"),
            last=max(dates, default="-"),
            currency="-",
            status=status,
        )

    @classmethod
    def rebuilt(cls, identifier, before, deleted, retained, inserted, status="rebuilt"):
        """The entry for an identifier given the dated rows `inserted`.

        `inserted` is the new rows' (date, currency) pairs in date order; the
        currency reported is the first row's.
        """
        return cls(
            identifier=identifier,
            before=before,
            deleted=deleted,
            retained=retained,
            inserted=len(inserted),
            first=inserted[0][0] if inserted else "-",
            last=inserted[-1][0] if inserted else "-",
            currency=inserted[0][1] if inserted else "-",
            status=status,
        )


class BackfillReport:
    """Reconciliation of what a rebuild changed, per identifier."""

    def __init__(self):
        self.entries = []
        self.failures = []
        self.warnings = []

    def extend(self, other):
        """Append another report's entries, warnings and failures to this one."""
        self.entries.extend(other.entries)
        self.warnings.extend(other.warnings)
        self.failures.extend(other.failures)

    def to_markdown(self):
        """Render the report for stdout and the Actions job summary."""
        lines = [
            "| Identifier | Before | Deleted | Kept | Inserted | First | Last "
            "| Ccy | Status |",
            "|---|---:|---:|---:|---:|---|---|---|---|",
        ]
        for entry in self.entries:
            lines.append(
                "| {e.identifier} | {e.before} | {e.deleted} | {e.retained} "
                "| {e.inserted} | {e.first} | {e.last} | {e.currency} "
                "| {e.status} |".format(e=entry)
            )

        if self.warnings:
            lines += ["", "**Warnings**", ""]
            lines += [f"- {warning}" for warning in self.warnings]

        if self.failures:
            lines += ["", "**Failures**", ""]
            lines += [f"- {failure}" for failure in self.failures]

        return "\n".join(lines)


def check_quoting_unit(identifier, quotes):
    """Return a warning when a series looks like it changed quoting unit.

    A switch between pence and pounds is a factor of 100. Flagging anything
    above 50 catches it without firing on genuine daily moves, which do not
    come close.
    """
    previous = None
    for quote in quotes:
        try:
            value = float(quote.price)
        except ValueError:
            continue
        if (
            previous
            and value
            and max(previous, value) / min(previous, value) > (QUOTING_UNIT_FACTOR)
        ):
            return (
                f"{identifier}: price moved from {previous} to {value} on "
                f"{quote.date}; check for a quoting unit change"
            )
        previous = value or previous
    return None


def is_removable_row(row):
    """Return True when a stored row may be deleted during a rebuild.

    A rebuild replaces what the source reports, but sources are not perfectly
    reliable: FT's historical endpoint intermittently omits a row or two from
    an identical request (893 vs 895 rows, observed against the live endpoint,
    with a narrow-window query confirming the omitted days are real). Deleting
    every row the source did not return this time would silently lose real
    trading days.

    A row that already carries a currency came from a dated source fetch, so it
    is kept when the source omits it. Rows with no currency predate the
    currency column and are exactly the scrape-dated, carry-forward data the
    rebuild exists to remove. A weekend row is never legitimate for these
    sources, so it is always removable.

    Every writer of the history stamps ISO dates, so a date that does not
    parse is a damaged file, and the ValueError stops the rebuild rather than
    deleting the row under a "rebuilt" status.
    """
    if datetime.date.fromisoformat(row.date).weekday() >= 5:
        return True
    return not row.currency


def rebuild_fx_rows(pairs, start, stored, now=None):
    """Rebuild FX rates from source data, from `start` onwards; write nothing.

    Uses the same rule as the price rebuild: a pair that fetches successfully
    has its rows from the start date replaced, while a pair that fails keeps
    everything it had.

    Args:
        pairs: Six-letter pair names
        start: Inclusive ISO start date
        stored: The stored rates, keyed on (Pair, Date) as read_fx_rows
            returns them; not modified
        now: Aware datetime the fetches judge each day's close by (default:
            the current time)

    Returns:
        (rows, report): every rate to store, and a BackfillReport with one
        entry per pair
    """
    stored = dict(stored)
    report = BackfillReport()

    for pair in pairs:
        quotes, error = fetch_with_retries(
            lambda: fetch_fx_quotes(pair, start, now=now)
        )
        existing = [key for key in stored if key[0] == pair]

        if error:
            report.failures.append(f"{pair}: {error}")
            report.entries.append(BackfillEntry.failed(pair, existing))
            continue

        doomed = [key for key in existing if key[1] >= start]
        for key in doomed:
            del stored[key]

        for quote in quotes:
            stored[(pair, quote.date)] = FxRow(pair, quote.date, quote.price)

        report.entries.append(
            BackfillEntry.rebuilt(
                pair,
                before=len(existing),
                deleted=len(doomed),
                retained=0,
                inserted=[(quote.date, "GBP") for quote in quotes],
            )
        )

    return list(stored.values()), report


def backfill_fx(pairs, start, data_dir=None, now=None):
    """Rebuild stored FX rates from `start` onwards and write the FX files.

    Reads fx_history.csv, rebuilds it with rebuild_fx_rows and writes the
    result with write_fx_files.

    Returns:
        BackfillReport
    """
    if data_dir is None:
        data_dir = DATA_DIR

    os.makedirs(data_dir, exist_ok=True)
    stored = read_fx_rows(os.path.join(data_dir, "fx_history.csv"))
    rows, report = rebuild_fx_rows(pairs, start, stored, now=now)
    write_fx_files(rows, data_dir)
    return report


def rebuild_price_rows(specs, start, stored, now=None):
    """Rebuild price history from source data, from `start` onwards.

    Deletes rather than upserting: carry-forward and scrape-dated rows sit on
    dates the sources never report, so they have no incoming row to replace
    them and an upsert alone would leave them in place.

    An instrument whose fetch fails keeps every row it already had. Rows
    earlier than `start`, and rows for identifiers no longer configured, are
    preserved either way. Fetches, but writes nothing.

    Args:
        specs: FundSpec instances to rebuild
        start: Inclusive ISO start date
        stored: The stored history, keyed on (Fund, Date) as
            read_price_history returns it; not modified
        now: Aware datetime the fetches judge sessions by (default: the
            current time)

    Returns:
        (rows, report): every row with a usable price to store, and a
        BackfillReport with one entry per published identifier
    """
    stored = dict(stored)
    report = BackfillReport()
    browser = LazyBrowser()

    try:
        for index, entry in enumerate(specs):
            spec = as_fund_spec(entry)
            quotes, error = fetch_with_retries(
                lambda: scrape_fund_quotes(
                    spec.source, spec.lookup_id, start, browser=browser, now=now
                )
            )

            if error:
                report.failures.append(f"{spec.lookup_id}: {error}")
                for identifier in spec.publish_ids:
                    kept = [key for key in stored if key[0] == identifier]
                    report.entries.append(BackfillEntry.failed(identifier, kept))
                continue

            warning = check_quoting_unit(spec.lookup_id, quotes)
            if warning:
                report.warnings.append(warning)

            fetched_dates = {quote.date for quote in quotes}
            for identifier in spec.publish_ids:
                existing = [key for key in stored if key[0] == identifier]
                doomed, retained = [], []
                for key in existing:
                    if key[1] < start or key[1] in fetched_dates:
                        continue
                    if is_removable_row(stored[key]):
                        doomed.append(key)
                    else:
                        retained.append(key)

                for key in doomed:
                    del stored[key]

                for quote in quotes:
                    if is_usable_price(quote.price):
                        stored[(identifier, quote.date)] = PriceRow(identifier, *quote)

                report.entries.append(
                    BackfillEntry.rebuilt(
                        identifier,
                        before=len(existing),
                        deleted=len(doomed),
                        retained=len(retained),
                        inserted=[(quote.date, quote.currency) for quote in quotes],
                    )
                )

            # The FT endpoint is unofficial; do not hammer it across 26 funds.
            if spec.source.upper() == "FT" and index < len(specs) - 1:
                time.sleep(FT_BACKFILL_PAUSE_SECONDS)
    finally:
        browser.close()

    rows = [row for row in stored.values() if is_usable_price(row.price)]
    return rows, report


def backfill_prices(specs, start, data_dir=None, now=None):
    """Rebuild stored price history from `start` onwards and write it.

    Reads prices_history.csv, rebuilds it with rebuild_price_rows, and
    writes the history files and the .price files. The FX rates are rebuilt
    separately, by backfill_fx; main() runs the two side by side.

    Args:
        specs: FundSpec instances to rebuild
        start: Inclusive ISO start date
        data_dir: Directory for output files (default: DATA_DIR)
        now: Aware datetime the fetches judge sessions by (default: the
            current time)

    Returns:
        BackfillReport
    """
    if data_dir is None:
        data_dir = DATA_DIR

    os.makedirs(data_dir, exist_ok=True)
    stored = read_price_history(os.path.join(data_dir, "prices_history.csv"))
    rows, report = rebuild_price_rows(specs, start, stored, now=now)

    # latest_prices.csv and the .price files describe what a fund is worth
    # now, so they cover configured funds only. History keeps everything,
    # including closed holdings, which are imported separately and have no
    # current value to report.
    configured = {
        identifier for entry in specs for identifier in as_fund_spec(entry).publish_ids
    }
    latest = {
        fund: row
        for fund, row in latest_rows_by_fund(rows).items()
        if fund in configured
    }
    write_history_files(rows, data_dir, latest=latest, now=now)

    for row in latest.values():
        write_latest_price_file(row[0], row[2], data_dir)

    return report


def import_closed_holdings(holdings, data_dir=None, now=None):
    """Import one-off history for instruments that are no longer held.

    Writes prices_history.csv and nothing else. latest_prices.csv, the 90-day
    window and the .price files all answer "what is this worth now"; a fund
    that stopped trading has no answer, and writing one would churn against
    the next daily run, which rebuilds those files from what it just fetched.

    Upserts and never deletes. The daily run and the rebuild own the
    identifiers in funds.txt; this owns identifiers that appear in neither, so
    the two cannot tread on each other.

    Each window is fetched through fetch_with_retries like every other fetch,
    with a LazyBrowser for the FT fallback to scraping; a holding that still
    fails is reported and the rest are imported.

    Args:
        holdings: ClosedHolding instances to import
        data_dir: Directory for output files (default: DATA_DIR)
        now: Aware datetime the fetches judge sessions by (default: the
            current time)

    Returns:
        BackfillReport
    """
    if data_dir is None:
        data_dir = DATA_DIR

    os.makedirs(data_dir, exist_ok=True)
    stored = read_price_history(os.path.join(data_dir, "prices_history.csv"))
    report = BackfillReport()
    browser = LazyBrowser()

    try:
        for holding in holdings:
            existing = [key for key in stored if key[0] == holding.identifier]

            # The window is inclusive at both ends, as the dispatch's is.
            quotes, error = fetch_with_retries(
                lambda: scrape_fund_quotes(
                    holding.source,
                    holding.lookup_id,
                    holding.start,
                    holding.end,
                    browser=browser,
                    now=now,
                )
            )
            if error:
                report.failures.append(f"{holding.identifier}: {error}")
                report.entries.append(
                    BackfillEntry.failed(holding.identifier, existing)
                )
                continue

            wanted = sorted(
                (
                    quote
                    for quote in quotes
                    if holding.start <= quote.date <= holding.end
                    and is_usable_price(quote.price)
                ),
                key=lambda quote: quote.date,
            )

            reported = {
                quote.currency
                for quote in wanted
                if quote.currency and quote.currency != holding.currency
            }
            if reported:
                report.failures.append(
                    f"{holding.identifier}: expected {holding.currency} but "
                    f"{holding.lookup_id} reported {', '.join(sorted(reported))}; "
                    f"the source may have resolved to a different listing"
                )
                report.entries.append(
                    BackfillEntry.failed(
                        holding.identifier,
                        existing,
                        status="skipped, currency mismatch",
                    )
                )
                continue

            warning = check_quoting_unit(holding.identifier, wanted)
            if warning:
                report.warnings.append(warning)

            for quote in wanted:
                stored[(holding.identifier, quote.date)] = PriceRow(
                    holding.identifier, quote.date, quote.price, holding.currency
                )

            report.entries.append(
                BackfillEntry.rebuilt(
                    holding.identifier,
                    before=len(existing),
                    deleted=0,
                    retained=len(existing),
                    inserted=[(quote.date, holding.currency) for quote in wanted],
                    status="imported",
                )
            )
    finally:
        browser.close()

    write_history_csv(list(stored.values()), data_dir)
    return report


# ===========================================================================
# Dividends: Yahoo events
# ===========================================================================


class DividendEvent(NamedTuple):
    """One dividend Yahoo reports: the ex-date and the gross amount per share."""

    ex_date: str  # ISO YYYY-MM-DD
    amount: str  # plain decimal text, in `currency`
    currency: str  # the instrument's price currency; "" when Yahoo gives none


class DeclaredDividend(NamedTuple):
    """The next dividend that has been announced.

    Yahoo gives the dates only; an issuer (SPEC-011) also states the amount.
    """

    ex_date: str
    pay_date: str  # "" when the source gives none or it does not follow the ex-date
    amount: str = ""  # "" when the source does not state it
    currency: str = ""  # the price currency of `amount`


def format_dividend_amount(value):
    """Format a per-share amount as plain decimal text.

    Yahoo holds dividends as float32 and the float64 it serves carries the
    noise: FLOS.L's 12.35p arrives as 12.349999. Seven significant digits is
    all a float32 holds, so rounding there recovers the published figure
    without discarding any real precision; the Decimal then keeps a small value
    out of exponent notation. (format_yahoo_price cannot be used: 12.349999 is
    a different float32 from 12.35, so its round trip keeps the noise.)
    """
    return format(decimal.Decimal(f"{float(value):.7g}").normalize(), "f")


def ticker_currency(ticker):
    """Return the currency Yahoo quotes a ticker in, or "" when it will not say."""
    try:
        return ticker.fast_info["currency"] or ""
    except Exception:
        return ""


def fetch_yahoo_dividends(symbol, start, end=None):
    """Fetch the dividend events of a symbol from Yahoo Finance.

    The same call as the daily bars with the corporate actions switched on:
    the bar of an ex-date carries the gross amount per share in its Dividends
    column. The amount is in the instrument's price currency, so a pence line
    stays in GBp exactly as its prices do.

    Args:
        symbol: Yahoo ticker (e.g. "IGLS.L", "QQQ")
        start: Inclusive ISO start date, or None for everything Yahoo has
        end: Exclusive ISO end date, or None for the latest bar; ignored
            when start is None

    Returns:
        list[DividendEvent], oldest first

    Raises:
        Exception: transport and API errors propagate so fetch_with_retries
            can retry them
    """
    ticker = yf.Ticker(symbol)
    if start is None:
        history = ticker.history(period="max", auto_adjust=False, actions=True)
    else:
        history = ticker.history(start=start, end=end, auto_adjust=False, actions=True)

    if "Dividends" not in history:
        return []

    currency = ticker_currency(ticker)
    events = []
    for timestamp, value in history["Dividends"].items():
        if value is None or math.isnan(float(value)) or float(value) <= 0:
            continue
        events.append(
            DividendEvent(
                timestamp.date().isoformat(), format_dividend_amount(value), currency
            )
        )
    return events


def parse_yahoo_date(value):
    """Return a date from the shapes Yahoo uses for one, or None.

    The calendar holds dates, the info endpoint epoch seconds. Anything else,
    including a value too large to be a time, is no date.
    """
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    try:
        if isinstance(value, str):
            return datetime.date.fromisoformat(value[:10])
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.datetime.fromtimestamp(value, datetime.timezone.utc).date()
    except (ValueError, OverflowError, OSError):
        return None
    return None


def fetch_yahoo_declared(symbol, today=None):
    """Return the next dividend Yahoo has announced, or None.

    `Ticker.calendar` first, then `Ticker.info` (`exDividendDate`,
    `dividendDate`) when the calendar has no ex-date still to come: Yahoo has
    a calendar for stocks and rarely for ETFs, and it raises for some funds.
    Only an ex-date today or later counts; the others are the last dividend,
    which the history already holds. Neither endpoint carries the declared
    amount.

    Raises:
        Exception: an info failure propagates so fetch_with_retries can retry
            it; a calendar failure is not an error, because info is asked next
    """
    today = today or datetime.date.today()
    ticker = yf.Ticker(symbol)
    try:
        calendar = ticker.calendar or {}
    except Exception:
        calendar = {}

    ex_date = parse_yahoo_date(calendar.get("Ex-Dividend Date"))
    pay_date = parse_yahoo_date(calendar.get("Dividend Date"))
    if ex_date is None or ex_date < today:
        info = ticker.info or {}
        ex_date = parse_yahoo_date(info.get("exDividendDate"))
        pay_date = parse_yahoo_date(info.get("dividendDate"))

    if ex_date is None or ex_date < today:
        return None
    if pay_date is None or pay_date < ex_date:
        return DeclaredDividend(ex_date.isoformat(), "")
    return DeclaredDividend(ex_date.isoformat(), pay_date.isoformat())


# ===========================================================================
# Dividends: storage and merge
# ===========================================================================


DIVIDENDS_HISTORY_FILE = "dividends_history.csv"
DIVIDENDS_UPCOMING_FILE = "dividends_upcoming.csv"


class DividendRow(NamedTuple):
    """One row of dividends_history.csv: a dividend paid, from one source.

    `source` is `YA`, an issuer code (DIVIDEND_SOURCE_CODES) or `config`
    (distributions.txt); see SOURCE_AUTHORITY. Fields are the file's text.
    """

    HEADER = ["Fund", "ExDate", "PayDate", "Amount", "Currency", "Source"]

    fund: str
    ex_date: str
    pay_date: str  # "" when no source gives one
    amount: str
    currency: str
    source: str


class UpcomingRow(NamedTuple):
    """One row of dividends_upcoming.csv: a dividend expected, not yet paid.

    `status` is `declared` (a source announced it) or `estimated` (projected
    from the history or distributions.txt); `as_of` is the run that last
    produced or confirmed the row. Fields are the file's text.
    """

    HEADER = ["Fund", "ExDate", "PayDate", "Amount", "Currency", "Status", "AsOf"]

    fund: str
    ex_date: str
    pay_date: str  # "" when not known
    amount: str  # "" when not known
    currency: str
    status: str
    as_of: str


DIVIDEND_HISTORY_HEADER = DividendRow.HEADER
DIVIDEND_UPCOMING_HEADER = UpcomingRow.HEADER


# The daily run re-reads this many days of Yahoo's dividend events; the whole
# history is read only when there is no dividends_history.csv yet.
DIVIDEND_WINDOW_DAYS = 400


class DividendRun(NamedTuple):
    """What every step of one dividend run shares, settled once at its start.

    `currencies` maps an identifier to the currency of its newest stored
    price: the price files are read for it once per run (stored_currencies).
    """

    today: datetime.date
    universe: Universe
    currencies: dict
    data_dir: str

    @classmethod
    def prepare(cls, universe, data_dir=None, today=None):
        """Settle a run: its date, the instrument map and the stored currencies.

        Args:
            universe: The funds.txt instruments as a Universe
            data_dir: Directory of the data files (default: DATA_DIR)
            today: The run date (default: today)
        """
        if data_dir is None:
            data_dir = DATA_DIR
        return cls(
            today or datetime.date.today(),
            universe,
            stored_currencies(data_dir),
            data_dir,
        )

    def price_currency(self, identifier):
        """Return the price currency of the instrument behind `identifier`.

        The first identifier it is published under that has a stored price
        gives it; "" when none has.
        """
        return first_currency(self.universe.published(identifier), self.currencies)


class DividendResults(list):
    """The day's dividend fetch: history rows plus what else Yahoo said.

    Rows are DividendRow.
    `declared` maps a lookup identifier to its announced next dividend and
    `fetched` holds the lookup identifiers whose events were read, so a
    failed instrument can be told from one that simply pays nothing.
    """

    def __init__(self, rows=None, failures=None, declared=None, fetched=None):
        super().__init__(rows or [])
        self.failures = failures or []
        # A pay-date source that could not be read: an Attention line, not a
        # failure, since Yahoo's rows and every stored pay date stand
        self.attention = []
        self.declared = declared or {}
        self.fetched = fetched or set()
        self.summary = []  # DividendSummaryRow, set by update_dividends


def read_dividend_history(data_dir):
    """Read dividends_history.csv as DividendRow keyed on (Fund, ExDate).

    A missing file is an empty history, and a row without a fund or an
    ex-date cannot be keyed, so it is skipped rather than stopping the run.
    """
    return read_keyed_csv(
        os.path.join(data_dir, DIVIDENDS_HISTORY_FILE),
        DividendRow.HEADER,
        fund_and_ex_date,
        row=DividendRow._make,
    )


def fund_and_ex_date(row):
    """The (Fund, ExDate) key of a dividend row, or None when it has neither."""
    return (row.fund, row.ex_date) if row.fund and row.ex_date else None


def write_dividend_history(rows, data_dir):
    """Write dividends_history.csv (DividendRow) sorted by ex-date then fund."""
    write_sorted_csv(
        os.path.join(data_dir, DIVIDENDS_HISTORY_FILE),
        DividendRow.HEADER,
        rows,
        key=lambda row: (row.ex_date, row.fund),
    )


# Which source a history row came from decides whether another may replace it:
# the issuer states the dividend, Yahoo reports it, the owner asserts it
# (distributions.txt). A row is replaced by an equal or higher source only.
SOURCE_AUTHORITY = {"config": 0, "YA": 1, "IS": 2, "IV": 2, "SS": 2, "Q4": 2, "ET": 2}


def source_authority(row):
    """Return how much a history row's source knows; an unknown source counts as YA."""
    return SOURCE_AUTHORITY.get(row.source, 1)


def merge_dividend_rows(stored, incoming):
    """Upsert incoming history rows into `stored`, keyed on (Fund, ExDate).

    An incoming row replaces the stored one, so a corrected amount applies and
    a rerun cannot duplicate. The exception is authority: a row from a source
    that knows less never replaces one from a source that knows more
    (SOURCE_AUTHORITY), so the owner's `config` row gives way to Yahoo's, and
    Yahoo's daily upsert cannot blank the pay date the issuer supplied.
    """
    for row in map(DividendRow._make, incoming):
        current = stored.get((row.fund, row.ex_date))
        if current is not None and source_authority(row) < source_authority(current):
            continue
        stored[(row.fund, row.ex_date)] = row


def collect_dividends(run, start=None):
    """Fetch Yahoo's dividend events and declared dividends for each YA fund.

    One fetch per instrument, published under every alias. Only YA has a
    dividend route; the other sources are covered by distributions.txt.
    Failures are isolated per instrument, as for prices. A calendar lookup
    that fails is only a warning: Yahoo has no calendar for most funds, and
    failing the run every day for an optional fact would hide real failures.

    Args:
        run: The DividendRun; events dated after its day are ignored
        start: Inclusive ISO start of the events window, None for all of them
    """
    results = DividendResults()

    for spec in run.universe.specs:
        if spec.source != "YA":
            continue

        events, error = fetch_with_retries(
            lambda: fetch_yahoo_dividends(spec.lookup_id, start)
        )
        if error:
            results.failures.append(f"{spec.lookup_id}: dividends: {error}")
            continue
        results.fetched.add(spec.lookup_id)

        for event in events:
            if event.ex_date > run.today.isoformat():
                continue
            for identifier in spec.publish_ids:
                results.append(
                    DividendRow(
                        identifier,
                        event.ex_date,
                        "",
                        event.amount,
                        event.currency,
                        "YA",
                    )
                )

        declared, error = fetch_with_retries(
            lambda: fetch_yahoo_declared(spec.lookup_id, run.today)
        )
        if error:
            log.warning(f"{spec.lookup_id}: declared dividend lookup failed: {error}")
        elif declared is not None:
            results.declared[spec.lookup_id] = declared

    return results


# A row stays in dividends_upcoming.csv this many days past its ex-date once it
# is in the history (the downstream matches a receipt against it), and for
# this many days whether or not it ever arrives (a "missing" dividend is
# visible for a month, not for ever).
UPCOMING_GRACE_DAYS = 7
UPCOMING_MAX_AGE_DAYS = 30


def read_dividend_upcoming(data_dir):
    """Read dividends_upcoming.csv as a list of UpcomingRow.

    A missing file has no rows, and a row without a fund or an ex-date is
    skipped rather than stopping the run.
    """
    rows = read_keyed_csv(
        os.path.join(data_dir, DIVIDENDS_UPCOMING_FILE),
        UpcomingRow.HEADER,
        fund_and_ex_date,
        row=UpcomingRow._make,
    )
    return list(rows.values())


def write_dividend_upcoming(rows, data_dir):
    """Write dividends_upcoming.csv (UpcomingRow) sorted by ex-date then fund."""
    write_sorted_csv(
        os.path.join(data_dir, DIVIDENDS_UPCOMING_FILE),
        UpcomingRow.HEADER,
        rows,
        key=lambda row: (row.ex_date, row.fund),
    )


# ===========================================================================
# Dividends: issuer sources
# ===========================================================================


ISHARES_PRODUCT_URL = "https://www.ishares.com/uk/individual/en/products/{product_id}"


# The page embeds its data model entity-escaped inside attributes; the
# distributions section is this container (SPEC-011).
ISHARES_TABLE_MARKER = "&quot;performance.distributions.table&quot;"


# How much of the page after the marker is unescaped and decoded: the table
# is a few kilobytes, the page megabytes.
ISHARES_TABLE_SPAN = 400_000


class IssuerDistribution(NamedTuple):
    """One distribution as the issuer states it."""

    ex_date: str  # ISO YYYY-MM-DD
    record_date: str  # "" when the issuer gives none
    pay_date: str  # "" when the issuer gives none or it precedes the ex-date
    amount: str  # decimal text in the share class's currency, major units


class IssuerTable(NamedTuple):
    """An issuer's distributions for one share class, oldest first."""

    currency: str  # the share class's currency; "" when the page does not say
    rows: tuple
    source: str  # the DIVIDEND_SOURCE_CODES entry the rows came from


def parse_ishares_distributions(text, product_id):
    """Read the distributions table of an iShares UK product page.

    The page holds the table behind its "Distributions" section as four
    parallel lists, newest first: `exDate`, `recordDate`, `payableDate` and
    `totalDistribution`. A page with no such table is an error, not an empty
    one: an accumulating class has none, and so does a page that has changed.

    Args:
        text: The page's HTML
        product_id: The product id, for the share class's currency and errors

    Returns:
        IssuerTable, oldest row first

    Raises:
        ValueError: no table, or a table that is not four lists of equal length
            holding real dates and amounts
    """
    label = f"iShares product {product_id}"
    start = text.find(ISHARES_TABLE_MARKER)
    if start < 0:
        raise ValueError(f"{label}: no distributions table")

    lead = max(0, start - 2000)
    segment = html.unescape(text[lead : start + ISHARES_TABLE_SPAN])
    at = segment.find(html.unescape(ISHARES_TABLE_MARKER))
    table, _ = json.JSONDecoder().raw_decode(segment[segment.rfind("{", 0, at) :])
    points = table.get("dataPointsByNameMap", {})
    if "exDate" not in points:
        raise ValueError(f"{label}: no distributions table")

    columns = [
        points.get(name, {}).get("value")
        for name in ("exDate", "recordDate", "payableDate", "totalDistribution")
    ]
    if not all(isinstance(column, list) for column in columns) or (
        len({len(column) for column in columns}) != 1
    ):
        raise ValueError(f"{label}: malformed distributions table")

    # The page holds dates as YYYYMMDD integers.
    rows = [
        issuer_row(
            parse_issuer_date(ex_value, "%Y%m%d", label),
            parse_issuer_date(record_value, "%Y%m%d", label, required=False),
            parse_issuer_date(pay_value, "%Y%m%d", label, required=False),
            parse_issuer_amount(amount, label),
        )
        for ex_value, record_value, pay_value, amount in zip(*columns)
    ]

    currency = re.search(
        r"&quot;currency&quot;:&quot;([A-Z]{3})&quot;,&quot;pId&quot;:"
        + re.escape(str(product_id))
        + r"\b",
        text,
    )
    return IssuerTable(
        currency.group(1) if currency else "", tuple(reversed(rows)), "IS"
    )


def fetch_ishares_distributions(product_id):
    """Fetch an iShares UK product page and return its distributions.

    One plain GET of the page the site itself serves (its robots.txt allows
    the product pages), the page being 1.5 to 3 MB.

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    response = http_get(ISHARES_PRODUCT_URL.format(product_id=product_id))
    return parse_ishares_distributions(response.text, product_id)


INVESCO_DISTRIBUTION_URL = (
    "https://dng-api.invesco.com/cache/v1/accounts/en_US/shareclasses/"
    "{cusip}/distribution?idType=cusip&productType=ETF"
)
SSGA_WORKBOOK_URL = (
    "https://www.ssga.com/library-content/products/fund-data/etfs/emea/"
    "spdr-etf-historical-distributions-uk-en.xlsx"
)
Q4_DIVIDEND_URL = (
    "https://{host}/feed/StockQuote.svc/GetDividendList"
    "?exchange={mic}&symbol={symbol}&pageSize=-1"
)
ETNET_DIVIDEND_URL = (
    "https://www.etnet.com.hk/www/eng/stocks/realtime/quote_dividend.php?code={code}"
)
SSGA_REQUEST_TIMEOUT = 60  # the workbook is 300 KB of zipped XML


def issuer_row(ex_date, record_date, pay_date, amount):
    """Build an IssuerDistribution, with a pay date before the ex-date as absent."""
    return IssuerDistribution(
        ex_date, record_date, pay_date if pay_date >= ex_date else "", amount
    )


def combine_same_ex_date(rows):
    """Return distribution rows with one per ex-date, oldest first.

    The history is keyed on (Fund, ExDate), so a final and a special dividend
    that go ex on one day are one entitlement: the amounts add and the later
    pay date stands.
    """
    by_date = {}
    for row in rows:
        kept = by_date.get(row.ex_date)
        if kept is None:
            by_date[row.ex_date] = row
            continue
        total = decimal.Decimal(kept.amount) + decimal.Decimal(row.amount)
        by_date[row.ex_date] = IssuerDistribution(
            row.ex_date,
            kept.record_date or row.record_date,
            max(kept.pay_date, row.pay_date),
            format(total, "f"),
        )
    return tuple(by_date[ex_date] for ex_date in sorted(by_date))


def parse_issuer_amount(value, label):
    """Return a non-negative finite amount as decimal text, or raise ValueError."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label}: malformed amount {value!r}")
    try:
        amount = decimal.Decimal(value.strip() if isinstance(value, str) else value)
    except (decimal.InvalidOperation, TypeError):
        raise ValueError(f"{label}: malformed amount {value!r}")
    if not amount.is_finite() or amount < 0:
        raise ValueError(f"{label}: malformed amount {value!r}")
    return format(amount, "f")


def parse_issuer_date(value, pattern, label, required=True):
    """Return an ISO date from text in `pattern`; "" when absent and not required.

    An integer is a YYYYMMDD date, which is how iShares holds them; it is not
    read through `pattern`, which would take 2026071 for a day in July.
    """
    if value is None or (isinstance(value, str) and value.strip() in ("", "--")):
        if required:
            raise ValueError(f"{label}: missing date")
        return ""
    try:
        if isinstance(value, int) and not isinstance(value, bool):
            return datetime.date(
                value // 10000, value // 100 % 100, value % 100
            ).isoformat()
        return (
            datetime.datetime.strptime(str(value).strip(), pattern).date().isoformat()
        )
    except ValueError:
        raise ValueError(f"{label}: malformed date {value!r}")


def single_currency(currencies, label):
    """Return the one currency of a table ("" for none); several are an error."""
    distinct = set(currencies)
    if len(distinct) > 1:
        raise ValueError(f"{label}: mixed currencies {', '.join(sorted(distinct))}")
    return distinct.pop() if distinct else ""


def parse_invesco_distributions(text, cusip):
    """Read the distribution list of Invesco's fund-data API (source IV).

    The API behind the product page answers a JSON object whose
    `distributions` list holds `exDate`, `recordDate`, `payDate` (ISO dates)
    and `distributionAmountPerUnit`, newest first, with the fund's
    `currencyCode`. Amounts are read as exact decimals.

    Returns:
        IssuerTable, oldest row first

    Raises:
        ValueError: not JSON, no list, or a row without a real date and amount
    """
    label = f"Invesco {cusip}"
    try:
        data = json.loads(text, parse_float=decimal.Decimal)
    except ValueError:
        raise ValueError(f"{label}: not JSON")
    listing = data.get("distributions") if isinstance(data, dict) else None
    if not isinstance(listing, list):
        raise ValueError(f"{label}: no distributions list")

    rows = []
    for entry in listing:
        if not isinstance(entry, dict):
            raise ValueError(f"{label}: malformed distribution {entry!r}")
        ex_date = parse_issuer_date(entry.get("exDate"), "%Y-%m-%d", label)
        rows.append(
            issuer_row(
                ex_date,
                parse_issuer_date(
                    entry.get("recordDate"), "%Y-%m-%d", label, required=False
                ),
                parse_issuer_date(
                    entry.get("payDate"), "%Y-%m-%d", label, required=False
                ),
                parse_issuer_amount(entry.get("distributionAmountPerUnit"), label),
            )
        )
    currency = data.get("currencyCode")
    return IssuerTable(
        currency if isinstance(currency, str) else "", combine_same_ex_date(rows), "IV"
    )


def fetch_invesco_distributions(cusip):
    """Fetch Invesco's distribution list for a CUSIP: one plain GET.

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    response = http_get(INVESCO_DISTRIBUTION_URL.format(cusip=cusip))
    return parse_invesco_distributions(response.text, cusip)


def parse_q4_distributions(text, symbol):
    """Read the dividend list of a Q4 Inc investor-relations feed (source Q4).

    `GetDividendListResult` holds `ExDate`, `RecordDate`, `PayDate`
    (`mm/dd/yyyy HH:MM:SS`, null when unset), `DividendAmount` and `Currency`
    per dividend.

    Returns:
        IssuerTable, oldest row first

    Raises:
        ValueError: not JSON, no list, or a row without a real date and amount
    """
    label = f"Q4 {symbol}"
    stamp = "%m/%d/%Y %H:%M:%S"
    try:
        data = json.loads(text, parse_float=decimal.Decimal)
    except ValueError:
        raise ValueError(f"{label}: not JSON")
    listing = data.get("GetDividendListResult") if isinstance(data, dict) else None
    if not isinstance(listing, list):
        raise ValueError(f"{label}: no dividend list")

    rows = []
    currencies = []
    for entry in listing:
        if not isinstance(entry, dict):
            raise ValueError(f"{label}: malformed dividend {entry!r}")
        rows.append(
            issuer_row(
                parse_issuer_date(entry.get("ExDate"), stamp, label),
                parse_issuer_date(entry.get("RecordDate"), stamp, label, False),
                parse_issuer_date(entry.get("PayDate"), stamp, label, False),
                parse_issuer_amount(entry.get("DividendAmount"), label),
            )
        )
        if isinstance(entry.get("Currency"), str) and entry["Currency"]:
            currencies.append(entry["Currency"])
    return IssuerTable(
        single_currency(currencies, label), combine_same_ex_date(rows), "Q4"
    )


def fetch_q4_distributions(source_id, symbol):
    """Fetch a Q4-hosted IR site's dividend list: one plain GET.

    Args:
        source_id: `<ir host>/<exchange MIC>`, e.g. ir.kinsalecapitalgroup.com/XNYS
        symbol: The ticker (the identifier on the dividend_sources.txt line)

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    host, mic = source_id.split("/", 1)
    response = http_get(
        Q4_DIVIDEND_URL.format(
            host=host, mic=mic, symbol=urllib.parse.quote(symbol, safe="")
        )
    )
    return parse_q4_distributions(response.text, symbol)


# A cash dividend as etnet words it: "Int Div HKD 0.1", "Fin Div HKD 0.06",
# "Sp Div HKD 0.063". A rights issue ("Rts 1 for 30 @HKD 2.6"), a bonus issue
# and the "No Int Div" placeholder do not match.
ETNET_CASH_DIVIDEND = re.compile(r"\bDiv\s+([A-Z]{3})\s+(\d+(?:\.\d+)?)")


def parse_etnet_distributions(text, code):
    """Read the dividend records table of an etnet quote page (source ET).

    The table's columns are Announcement Date, Financial Year, Particular,
    Ex-date, Book Closed Date (From), Book Closed Date (Until) and Payable
    Date, dates `dd/mm/yyyy` or `--`. Only cash-dividend rows are kept, the
    amount and currency read from the Particular text. The book-closed dates
    are not the record date, which etnet does not state, so none is read.

    Returns:
        IssuerTable, oldest row first (an empty table for a company that has
        never paid)

    Raises:
        ValueError: not the dividend page, or a cash row with a bad date
    """
    label = f"etnet {code}"
    if "Payable Date" not in text or "figureTable" not in text:
        raise ValueError(f"{label}: no dividend records table")

    rows = []
    currencies = []
    for record in re.findall(r'<tr class="(?:even|odd)Row".*?</tr>', text, re.S):
        cells = [
            html.unescape(re.sub(r"<[^>]+>", "", cell)).strip()
            for cell in re.findall(r"<td[^>]*>(.*?)</td>", record, re.S)
        ]
        if len(cells) != 7:
            raise ValueError(f"{label}: malformed row {cells!r}")
        match = ETNET_CASH_DIVIDEND.search(cells[2])
        if not match:
            continue
        currencies.append(match.group(1))
        rows.append(
            issuer_row(
                parse_issuer_date(cells[3], "%d/%m/%Y", label),
                "",
                parse_issuer_date(cells[6], "%d/%m/%Y", label, required=False),
                parse_issuer_amount(match.group(2), label),
            )
        )
    return IssuerTable(
        single_currency(currencies, label), combine_same_ex_date(rows), "ET"
    )


def fetch_etnet_distributions(code):
    """Fetch an HK stock's etnet dividend records: one plain GET.

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    response = http_get(ETNET_DIVIDEND_URL.format(code=code))
    return parse_etnet_distributions(response.text, code)


SSGA_COLUMNS = {
    "ISIN": "isin",
    "CURRENCY": "currency",
    "EX-DATE": "ex",
    "RECORD DATE": "record",
    "PAYMENT DATE": "pay",
    "DISTRIBUTION": "amount",
}
_SPREADSHEET = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_PACKAGE_RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_DOCUMENT_RELS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def read_xlsx_rows(content):
    """Yield the first sheet's rows of an .xlsx as {column letter: text} dicts.

    The standard library reads the zip and its XML: no spreadsheet package is
    a dependency. Shared strings, inline strings and numbers are supported,
    which is all a data export uses.

    Raises:
        ValueError: not a workbook
    """
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            workbook = ET.fromstring(archive.read("xl/workbook.xml"))
            relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
            sheet = workbook.find(f"{_SPREADSHEET}sheets/{_SPREADSHEET}sheet")
            target = {
                rel.get("Id"): rel.get("Target")
                for rel in relationships.iter(f"{_PACKAGE_RELS}Relationship")
            }[sheet.get(f"{_DOCUMENT_RELS}id")]
            strings = []
            if "xl/sharedStrings.xml" in archive.namelist():
                strings = [
                    "".join(t.text or "" for t in item.iter(f"{_SPREADSHEET}t"))
                    for item in ET.fromstring(archive.read("xl/sharedStrings.xml"))
                ]
            rows = []
            path = "xl/" + target.lstrip("/").removeprefix("xl/")
            for _, element in ET.iterparse(archive.open(path)):
                if element.tag != f"{_SPREADSHEET}row":
                    continue
                cells = {}
                for cell in element.findall(f"{_SPREADSHEET}c"):
                    column = "".join(c for c in cell.get("r", "") if c.isalpha())
                    if cell.get("t") == "inlineStr":
                        text = "".join(
                            t.text or "" for t in cell.iter(f"{_SPREADSHEET}t")
                        )
                    else:
                        value = cell.find(f"{_SPREADSHEET}v")
                        if value is None or value.text is None:
                            continue
                        text = (
                            strings[int(value.text)]
                            if cell.get("t") == "s"
                            else value.text
                        )
                    cells[column] = text
                rows.append(cells)
                element.clear()
            return rows
    except (zipfile.BadZipFile, KeyError, AttributeError, ET.ParseError, IndexError):
        raise ValueError("not a readable workbook")


def parse_ssga_distributions(content, isin):
    """Read one fund's rows from SSGA's historical-distributions workbook (SS).

    One workbook covers every SPDR ETF in EMEA: a header row names the
    columns (ISIN, CURRENCY, EX-DATE, RECORD DATE, PAYMENT DATE, DISTRIBUTION),
    dates are `dd/mm/yyyy` text. The fund's rows are those of its ISIN.

    Returns:
        IssuerTable, oldest row first

    Raises:
        ValueError: not a workbook, a missing column, a bad cell in the fund's
            rows, or no row for the ISIN (a wrong id is not an empty table)
    """
    label = f"SSGA {isin}"
    try:
        sheet = read_xlsx_rows(content)
    except ValueError as error:
        raise ValueError(f"{label}: {error}")

    columns = None
    rows = []
    currencies = []
    for cells in sheet:
        if columns is None:
            found = {
                SSGA_COLUMNS[text.strip().upper()]: letter
                for letter, text in cells.items()
                if text.strip().upper() in SSGA_COLUMNS
            }
            if len(found) == len(SSGA_COLUMNS):
                columns = found
            continue
        if cells.get(columns["isin"], "").strip() != isin:
            continue
        rows.append(
            issuer_row(
                parse_issuer_date(cells.get(columns["ex"]), "%d/%m/%Y", label),
                parse_issuer_date(
                    cells.get(columns["record"]), "%d/%m/%Y", label, required=False
                ),
                parse_issuer_date(
                    cells.get(columns["pay"]), "%d/%m/%Y", label, required=False
                ),
                parse_issuer_amount(cells.get(columns["amount"]), label),
            )
        )
        currencies.append(cells.get(columns["currency"], "").strip())
    if columns is None:
        raise ValueError(f"{label}: no header row")
    if not rows:
        raise ValueError(f"{label}: no distributions for this ISIN")
    return IssuerTable(
        single_currency([c for c in currencies if c], label),
        combine_same_ex_date(rows),
        "SS",
    )


# The workbook is one download per run, shared by every SPDR instrument.
_ssga_workbook = {}


def clear_issuer_caches():
    """Forget what the run cached: the SSGA workbook."""
    _ssga_workbook.clear()


def fetch_ssga_distributions(isin):
    """Return a fund's table from SSGA's workbook, downloading it once per run.

    robots.txt allows /library-content/products/fund-data/. A failed download
    is not cached, so the retry fetches again.

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    if "content" not in _ssga_workbook:
        response = http_get(SSGA_WORKBOOK_URL, timeout=SSGA_REQUEST_TIMEOUT)
        _ssga_workbook["content"] = response.content
    return parse_ssga_distributions(_ssga_workbook["content"], isin)


# Source codes a dividend_sources.txt line may name (SPEC-011, SPEC-012): the
# issuer or its exchange partner that states the pay date, each with the fetch
# of its table for a DividendSource. The fetchers are looked up when called, so
# a test can patch one by name.
ISSUER_FETCHERS = {
    "IS": lambda source: fetch_ishares_distributions(source.source_id),
    "IV": lambda source: fetch_invesco_distributions(source.source_id),
    "SS": lambda source: fetch_ssga_distributions(source.source_id),
    "Q4": lambda source: fetch_q4_distributions(source.source_id, source.identifier),
    "ET": lambda source: fetch_etnet_distributions(source.source_id),
}
DIVIDEND_SOURCE_CODES = tuple(ISSUER_FETCHERS)


def fetch_issuer_table(source):
    """Fetch the distribution table of a configured DividendSource."""
    fetch = ISSUER_FETCHERS.get(source.source)
    if fetch is None:
        raise ValueError(f"{source.identifier}: no fetch for source {source.source!r}")
    return fetch(source)


# An issuer date this many days from a Yahoo row with the same amount is the
# same dividend dated differently (SPEC-011).
ISSUER_TWIN_DAYS = 3


class IssuerAmount(NamedTuple):
    """An issuer's amount put in the currency of the row it is compared with."""

    text: str
    currency: str
    tolerance: decimal.Decimal  # half a unit of the issuer's last decimal place


def issuer_amount(text, class_currency, target_currency):
    """Return an issuer amount in `target_currency`, or None when it has none.

    The issuer states a distribution in the share class's currency in major
    units; the history holds Yahoo's in the instrument's price currency, which
    for a London line is often pence. A page that names no currency is taken
    to be in the row's. Zero is no amount (the issuer lists the empty first
    period of a fund as 0.0), and two unrelated currencies cannot be compared.

    Args:
        text: The issuer's decimal text
        class_currency: The share class's currency, "" when the page gives none
        target_currency: The stored row's currency, "" when it has none
    """
    value = decimal.Decimal(text)
    if value <= 0:
        return None

    if target_currency == "GBp" and class_currency in ("", "GBP"):
        factor, currency = 100, "GBp"
    elif target_currency == "":
        factor, currency = 1, class_currency
    elif class_currency in ("", target_currency):
        factor, currency = 1, target_currency
    else:
        return None

    places = max(0, -value.as_tuple().exponent)
    tolerance = decimal.Decimal(factor) / decimal.Decimal(10) ** places / 2
    return IssuerAmount(format((value * factor).normalize(), "f"), currency, tolerance)


def amounts_agree(stored_text, amount):
    """Return whether a stored amount equals an issuer's within its rounding."""
    try:
        stored = decimal.Decimal(stored_text)
    except decimal.InvalidOperation:
        return False
    return abs(stored - decimal.Decimal(amount.text)) <= amount.tolerance


def day_gap(first, second):
    """Return the days between two ISO dates, or None when either is not one."""
    try:
        return abs(
            (
                datetime.date.fromisoformat(first) - datetime.date.fromisoformat(second)
            ).days
        )
    except ValueError:
        return None


def issuer_declared(table, price_currency, today):
    """Return the next distribution an issuer has announced, or None.

    The earliest row with an ex-date after today (the others are history, see
    apply_issuer_table), with the amount it states in the price currency; an
    amount that is zero or cannot be put in that currency is left empty, so
    the upcoming row falls back to the last paid.
    """
    future = [row for row in table.rows if row.ex_date > today.isoformat()]
    if not future:
        return None

    row = min(future, key=lambda candidate: candidate.ex_date)
    amount = issuer_amount(row.amount, table.currency, price_currency)
    if amount is None:
        return DeclaredDividend(row.ex_date, row.pay_date)
    return DeclaredDividend(row.ex_date, row.pay_date, amount.text, amount.currency)


def apply_issuer_table(run, history, identifier, table, start=None):
    """Merge an issuer's past distributions into one identifier's history rows.

    Each distribution dated today or earlier (and on or after `start`) becomes
    the row for its ex-date with the table's Source (`IS`, `IV`, `SS`, `Q4` or
    `ET`): a Yahoo row gains the pay date;
    a distribution Yahoo lacks is inserted; the amount stays Yahoo's when the
    two agree within the issuer's rounding and is the issuer's when they
    differ. A Yahoo row within ISSUER_TWIN_DAYS of an issuer date, with the
    same amount and a date the issuer does not list, is the same dividend dated
    differently: the issuer's date wins and the twin goes, so none is left to
    be written again from Yahoo's window tomorrow.

    Args:
        run: The DividendRun; distributions after its day are not history, and
            a row inserted takes the instrument's price currency
        history: dividends_history rows keyed on (Fund, ExDate)
        identifier: The Fund value the rows are stored under
        table: IssuerTable from the issuer's page
        start: Inclusive ISO date to apply from, None for all of them

    Returns:
        The merged history, a new dict; `history` is left as it was
    """
    price_currency = run.price_currency(identifier)
    issuer_dates = {row.ex_date for row in table.rows}
    history = dict(history)

    for row in table.rows:
        if row.ex_date > run.today.isoformat() or row.ex_date < (start or ""):
            continue

        current = history.get((identifier, row.ex_date))
        twins = []
        for (fund, ex_date), stored in history.items():
            if fund != identifier or stored.source != "YA" or ex_date in issuer_dates:
                continue
            gap = day_gap(ex_date, row.ex_date)
            if gap is None or gap > ISSUER_TWIN_DAYS:
                continue
            amount = issuer_amount(
                row.amount, table.currency, stored.currency or price_currency
            )
            if amount is not None and amounts_agree(stored.amount, amount):
                twins.append((gap, ex_date))
        twins.sort()
        base = current or (history[(identifier, twins[0][1])] if twins else None)

        amount = issuer_amount(
            row.amount,
            table.currency,
            (base.currency if base else "") or price_currency,
        )
        if amount is not None and (
            base is None or not amounts_agree(base.amount, amount)
        ):
            text, currency = amount.text, amount.currency
        elif base is not None:
            text = base.amount
            currency = base.currency or (amount.currency if amount else "")
        else:
            continue

        merged = DividendRow(
            identifier,
            row.ex_date,
            row.pay_date or (base.pay_date if base else ""),
            text,
            currency,
            table.source,
        )
        for _, ex_date in twins:
            del history[(identifier, ex_date)]
        history[(identifier, row.ex_date)] = merged

    return history


# Pause between two issuer pages: they are 1.5 to 3 MB each (SPEC-011).
ISSUER_PAUSE_SECONDS = 1


class IssuerResults:
    """The day's issuer fetch (SPEC-011).

    `tables` maps the lookup identifier of each instrument whose page was read
    to its IssuerTable; `requested` holds every configured lookup identifier,
    and `failures` the "<identifier>: pay dates: <error>" lines of the pages
    that could not be read.
    """

    def __init__(self):
        self.tables = {}
        self.requested = set()
        self.failures = []


def collect_issuer_tables(run, sources):
    """Fetch each configured instrument's distribution table, once.

    Retried by `fetch_with_retries()` and paced; one instrument failing, by
    network, status or a page that has changed, never stops the others.

    Args:
        run: The DividendRun
        sources: DividendSource lines from dividend_sources.txt
    """
    results = IssuerResults()
    clear_issuer_caches()
    for index, source in enumerate(sources):
        lookup_id = run.universe.lookup_of[source.identifier]
        results.requested.add(lookup_id)
        if index:
            time.sleep(ISSUER_PAUSE_SECONDS)

        table, error = fetch_with_retries(lambda: fetch_issuer_table(source))
        if error:
            results.failures.append(f"{source.identifier}: pay dates: {error}")
        else:
            results.tables[lookup_id] = table
    return results


def merge_issuer_tables(run, history, tables, start=None):
    """Apply each fetched table to its instrument's rows under every alias.

    Args:
        run: The DividendRun
        history: dividends_history rows keyed on (Fund, ExDate)
        tables: Lookup identifier -> IssuerTable
        start: Inclusive ISO date to apply from, None for all of them

    Returns:
        (the merged history, lookup identifier -> the DeclaredDividend the
        issuer announced, for the instruments that have one)
    """
    declared = {}
    for spec in run.universe.specs:
        table = tables.get(spec.lookup_id)
        if table is None:
            continue

        for identifier in spec.publish_ids:
            history = apply_issuer_table(run, history, identifier, table, start)
        price_currency = run.price_currency(spec.lookup_id)
        announced = issuer_declared(table, price_currency, run.today)
        if announced is not None:
            declared[spec.lookup_id] = announced
    return history, declared


# ===========================================================================
# Dividends: estimates and the upcoming file
# ===========================================================================


# The frequency and the next dividend are read from the twelve months of
# ex-dates up to the last one (SPEC-010).
ESTIMATE_WINDOW_DAYS = 365


# A payer silent for a whole period plus this many days has stopped paying.
ESTIMATE_STOP_MARGIN_DAYS = 45


# Median gap between ex-dates, in days, up to which a frequency applies, as
# (limit, months in the period). Anything longer is annual.
FREQUENCY_BANDS = ((45, 1), (135, 3), (270, 6))


class EstimatedDividend(NamedTuple):
    """A projected dividend: the next ex-date and what it is expected to pay."""

    ex_date: str
    pay_date: str  # "" when no payment lag is known
    amount: str  # "" when no amount is known
    currency: str


def last_day_of_month(year, month):
    """Return the number of days in a month."""
    first_of_next = datetime.date(year + month // 12, month % 12 + 1, 1)
    return (first_of_next - datetime.timedelta(days=1)).day


def add_months(day, months):
    """Return `day` moved by whole calendar months, clamped to the month's end."""
    year, month_index = divmod(day.year * 12 + day.month - 1 + months, 12)
    month = month_index + 1
    return datetime.date(year, month, min(day.day, last_day_of_month(year, month)))


def detect_period_months(ex_dates):
    """Return the payment period in months (1, 3, 6 or 12) from ex-dates.

    The median gap decides, so one special dividend does not turn a quarterly
    payer into a monthly one. A single date shows no spacing and reads as
    annual.
    """
    ordered = sorted(set(ex_dates))
    if len(ordered) < 2:
        return 12
    gap = statistics.median(
        (later - earlier).days for earlier, later in zip(ordered, ordered[1:])
    )
    for limit, months in FREQUENCY_BANDS:
        if gap <= limit:
            return months
    return 12


def next_period_start(last_ex, months, today):
    """Return `last_ex` plus whole periods: the first such date on or after today.

    Counted from `last_ex` each time rather than stepping from the previous
    result, so month-end clamping does not drift (31 January, 30 April).
    """
    periods = 1
    while add_months(last_ex, months * periods) < today:
        periods += 1
    return add_months(last_ex, months * periods)


def estimate_next_dividend(rows, today):
    """Project an instrument's next dividend from its history (SPEC-010).

    The next ex-date is the last one plus the period, moved on by whole
    periods until it is today or later; the amount and currency are the last
    paid. The period is read from the twelve months to the last ex-date, not
    to today: a semi-annual payer whose next dividend is not yet reported has
    one ex-date in the twelve months to today and would read as annual. An
    instrument silent for a period and a margin has stopped and gets no
    estimate. A pay date is projected only when the last row has one.

    Args:
        rows: One instrument's DividendRow history rows, in any order
        today: The run date

    Returns:
        EstimatedDividend, or None when there is nothing to project from
    """
    dated = []
    for row in rows:
        try:
            ex_date = datetime.date.fromisoformat(row.ex_date)
        except ValueError:
            continue
        if ex_date <= today:
            dated.append((ex_date, row))
    if not dated:
        return None

    dated.sort(key=lambda item: item[0])
    last_ex, last_row = dated[-1]
    window_start = last_ex - datetime.timedelta(days=ESTIMATE_WINDOW_DAYS)
    months = detect_period_months(ex for ex, _ in dated if ex > window_start)
    if (today - last_ex).days > months * 31 + ESTIMATE_STOP_MARGIN_DAYS:
        return None

    next_ex = next_period_start(last_ex, months, today)

    pay_date = ""
    try:
        lag = datetime.date.fromisoformat(last_row.pay_date) - last_ex
    except ValueError:
        lag = None
    if lag is not None and lag.days >= 0:
        pay_date = (next_ex + lag).isoformat()

    return EstimatedDividend(
        next_ex.isoformat(), pay_date, last_row.amount, last_row.currency
    )


def slot_date(month, day, year):
    """Return a configured (month, day) in a year; 29 February clamps to 28."""
    return datetime.date(year, month, min(day, last_day_of_month(year, month)))


def distribution_estimate(dist, currency, today):
    """Return the next dividend a distributions.txt line schedules.

    The next occurrence of one of its ex-dates on or after `today`, paid the
    line's offset later, for that slot's amount ("" when not known).
    """
    candidates = [
        (slot_date(month, day, year), slot)
        for year in (today.year, today.year + 1)
        for slot, (month, day) in enumerate(dist.xd_dates)
    ]
    ex_date, slot = min(item for item in candidates if item[0] >= today)
    pay_date = ex_date + datetime.timedelta(days=dist.pay_offset_days)
    return EstimatedDividend(
        ex_date.isoformat(), pay_date.isoformat(), dist.amounts[slot], currency
    )


def distribution_history_rows(dist, currency, today):
    """Return the `config` history rows a distributions.txt line asserts.

    Only a line with amounts and an as-of date asserts anything: for each
    ex-date with an amount, its latest occurrence on or before the as-of date
    (and today, so a mistyped future date cannot assert a dividend that has not
    happened). Without the date, nothing says when the amounts were true, and
    every later occurrence would be recorded as paid at an old amount.
    """
    if not dist.as_of:
        return []

    limit = min(datetime.date.fromisoformat(dist.as_of), today)
    rows = []
    for (month, day), amount in zip(dist.xd_dates, dist.amounts):
        if not amount:
            continue
        ex_date = slot_date(month, day, limit.year)
        if ex_date > limit:
            ex_date = slot_date(month, day, limit.year - 1)
        pay_date = ex_date + datetime.timedelta(days=dist.pay_offset_days)
        rows.append(
            DividendRow(
                dist.identifier,
                ex_date.isoformat(),
                pay_date.isoformat(),
                amount,
                currency,
                "config",
            )
        )
    return rows


def upcoming_rows_for(
    run, identifier, stored, history_dates, last_paid, *, declared=None, estimate=None
):
    """Return one instrument's upcoming rows, oldest ex-date first.

    The file is a state, not a log: a projection is recomputed every run, so a
    stored estimate with an ex-date still to come is dropped and replaced by
    today's. A stored declaration is kept until Yahoo names a different one,
    so a day on which the calendar lookup fails does not retract it. A row
    past its ex-date leaves once it is in the history and a week old, or at
    any rate after a month. A declaration not yet in the history stands for
    the period: no estimate is written beside it.

    Args:
        run: The DividendRun; its day is also the rows' AsOf
        identifier: The Fund value of the rows
        stored: The instrument's UpcomingRows from the previous run
        history_dates: Its ex-dates in dividends_history.csv
        last_paid: (amount, currency) of its latest history row
        declared: Today's DeclaredDividend, or None
        estimate: Today's EstimatedDividend, or None
    """
    as_of = run.today.isoformat()
    rows = {}

    for row in stored:
        try:
            age = (run.today - datetime.date.fromisoformat(row.ex_date)).days
        except ValueError:
            continue
        if age <= 0:
            if row.status == "estimated" or declared is not None:
                continue
        elif age > UPCOMING_MAX_AGE_DAYS:
            continue
        elif age > UPCOMING_GRACE_DAYS and row.ex_date in history_dates:
            continue
        rows[row.ex_date] = row._replace(fund=identifier)

    if declared is not None:
        amount, currency = last_paid
        if declared.amount:
            amount, currency = declared.amount, declared.currency
        rows[declared.ex_date] = UpcomingRow(
            identifier,
            declared.ex_date,
            declared.pay_date,
            amount,
            currency,
            "declared",
            as_of,
        )

    pending = any(
        row.status == "declared"
        and row.ex_date >= as_of
        and row.ex_date not in history_dates
        for row in rows.values()
    )
    if estimate is not None and not pending:
        rows[estimate.ex_date] = UpcomingRow(
            identifier,
            estimate.ex_date,
            estimate.pay_date,
            estimate.amount,
            estimate.currency,
            "estimated",
            as_of,
        )

    return [rows[ex_date] for ex_date in sorted(rows)]


def merge_by_ex_date(rows_by_fund, identifiers):
    """Return ex-date -> row over several identifiers of one instrument.

    An alias may carry rows the lookup identifier does not, so an instrument's
    rows are the union; where identifiers agree on an ex-date the lookup
    identifier's row wins.
    """
    merged = {}
    for identifier in reversed(identifiers):
        merged.update(rows_by_fund.get(identifier, {}))
    return merged


def build_dividend_upcoming(run, distributions, history, stored, declared):
    """Build dividends_upcoming.csv from the day's inputs.

    Only the instruments in funds.txt get rows: a closed holding is not held,
    so nothing is expected of it, and a fund removed from funds.txt loses its
    rows. An instrument with a line in distributions.txt takes its estimate
    from that line; the others from the pattern of their history. Everything
    is computed once on the lookup identifier and published under every alias.

    Args:
        run: The DividendRun
        distributions: Distribution lines from distributions.txt
        history: dividends_history.csv rows keyed on (Fund, ExDate)
        stored: The previous run's upcoming rows
        declared: Lookup identifier -> DeclaredDividend for today
    """
    history_by_fund = {}
    for (fund, ex_date), row in history.items():
        history_by_fund.setdefault(fund, {})[ex_date] = row
    stored_by_fund = {}
    for row in stored:
        stored_by_fund.setdefault(row.fund, []).append(row)
    schedule_for = {dist.identifier: dist for dist in distributions}

    rows = []
    for spec in run.universe.specs:
        identifiers = spec.publish_ids

        instrument_history = merge_by_ex_date(history_by_fund, identifiers)
        ordered = [
            instrument_history[ex_date] for ex_date in sorted(instrument_history)
        ]
        last_paid = (ordered[-1].amount, ordered[-1].currency) if ordered else ("", "")

        schedule = next(
            (schedule_for[i] for i in identifiers if i in schedule_for), None
        )
        if schedule is not None:
            currency = run.price_currency(spec.lookup_id)
            estimate = distribution_estimate(schedule, currency, run.today)
        else:
            estimate = estimate_next_dividend(ordered, run.today)

        instrument_stored = merge_by_ex_date(
            {
                i: {row.ex_date: row for row in stored_by_fund.get(i, [])}
                for i in identifiers
            },
            identifiers,
        )

        merged = upcoming_rows_for(
            run,
            spec.lookup_id,
            list(instrument_stored.values()),
            set(instrument_history),
            last_paid,
            declared=declared.get(spec.lookup_id),
            estimate=estimate,
        )
        for identifier in identifiers:
            rows.extend(row._replace(fund=identifier) for row in merged)

    return sorted(rows, key=lambda row: (row.ex_date, row.fund))


def stored_currencies(data_dir):
    """Return identifier -> the currency of its newest stored price."""
    return {fund: row.currency for fund, row in newest_stored_rows(data_dir).items()}


def first_currency(identifiers, currencies):
    """Return the first known currency among an instrument's identifiers."""
    return next((currencies[i] for i in identifiers if currencies.get(i)), "")


def config_history_rows(run, distributions):
    """Return the `config` history rows of every distributions.txt line."""
    rows = []
    for dist in distributions:
        identifiers = run.universe.published(dist.identifier)
        currency = run.price_currency(dist.identifier)
        for row in distribution_history_rows(dist, currency, run.today):
            rows.extend(row._replace(fund=identifier) for identifier in identifiers)
    return rows


def publish_upcoming(run, distributions, history, declared):
    """Rebuild dividends_upcoming.csv and return (previous rows, new rows)."""
    previous = read_dividend_upcoming(run.data_dir)
    upcoming = build_dividend_upcoming(run, distributions, history, previous, declared)
    write_dividend_upcoming(upcoming, run.data_dir)
    return previous, upcoming


# ===========================================================================
# Dividends: the daily update and the rebuild
# ===========================================================================


def update_dividends(universe, distributions, data_dir=None, today=None, sources=()):
    """Run the daily dividend update and write both dividend files.

    Upserts Yahoo's events into dividends_history.csv, adds the rows
    distributions.txt asserts, applies the issuers' tables (pay dates, amounts,
    the distributions Yahoo lacks), then rebuilds dividends_upcoming.csv, where
    an issuer's declared distribution replaces Yahoo's. The history is read
    whole only when there is none yet; afterwards the daily run re-reads
    DIVIDEND_WINDOW_DAYS of Yahoo's events, enough to pick up a correction, and
    never deletes (a rebuild does that: backfill_dividends).

    Args:
        universe: The funds.txt instruments as a Universe (built once in main())
        distributions: Distribution lines from distributions.txt
        data_dir: Directory for output files (default: DATA_DIR)
        today: The run date (default: today)
        sources: DividendSource lines from dividend_sources.txt

    Returns:
        DividendResults whose `failures` lists the instruments that could not
        be fetched; their stored rows are untouched
    """
    run = DividendRun.prepare(universe, data_dir, today)
    os.makedirs(run.data_dir, exist_ok=True)
    first_run = not os.path.isfile(os.path.join(run.data_dir, DIVIDENDS_HISTORY_FILE))
    window = datetime.timedelta(days=DIVIDEND_WINDOW_DAYS)
    start = None if first_run else (run.today - window).isoformat()

    results = collect_dividends(run, start)
    issuers = collect_issuer_tables(run, sources)
    results.attention.extend(issuers.failures)
    history = read_dividend_history(run.data_dir)
    merge_dividend_rows(history, results)
    merge_dividend_rows(history, config_history_rows(run, distributions))
    history, declared = merge_issuer_tables(run, history, issuers.tables)
    results.declared.update(declared)
    write_dividend_history(list(history.values()), run.data_dir)

    previous, upcoming = publish_upcoming(run, distributions, history, results.declared)
    results.summary = build_dividend_summary(previous, upcoming, run.universe)
    return results


def rebuild_issuer_rows(run, history, spec, table, start):
    """Rebuild the `IS` rows of an instrument that has no Yahoo route.

    The instrument's `IS` rows from `start` are replaced by what the issuer
    says now; with no table (its page failed) they all stay. Rows of other
    sources are never touched.

    Returns:
        (the rebuilt history, report entries, DeclaredDividend by lookup
        identifier); `history` is left as it was
    """
    history = dict(history)
    counts = []
    for identifier in spec.publish_ids:
        existing = [key for key in history if key[0] == identifier]
        doomed = (
            [
                key
                for key in existing
                if history[key].source in DIVIDEND_SOURCE_CODES
                and key[1] >= (start or "")
            ]
            if table is not None
            else []
        )
        for key in doomed:
            del history[key]
        counts.append((identifier, existing, doomed))

    tables = {} if table is None else {spec.lookup_id: table}
    history, declared = merge_issuer_tables(run, history, tables, start)
    if table is None:
        items = [BackfillEntry.failed(ident, existing) for ident, existing, _ in counts]
        return history, items, declared

    items = []
    for identifier, existing, doomed in counts:
        rows = sorted(
            row
            for key, row in history.items()
            if key[0] == identifier
            and row.source in DIVIDEND_SOURCE_CODES
            and key[1] >= (start or "")
        )
        items.append(
            BackfillEntry.rebuilt(
                identifier,
                before=len(existing),
                deleted=len(doomed),
                retained=len(existing) - len(doomed),
                inserted=[(row.ex_date, row.currency) for row in rows],
            )
        )
    return history, items, declared


def fetch_rebuild_events(run, start=None):
    """Fetch Yahoo's dividend events of each YA instrument, for the rebuild.

    Retried by `fetch_with_retries()`; one instrument failing never stops the
    others.

    Returns:
        (lookup identifier -> its DividendEvents dated the run's day or
        earlier, for the instruments that fetched; the
        "<identifier>: dividends: <error>" lines of those that did not)
    """
    events, failures = {}, []
    for spec in run.universe.specs:
        if spec.source != "YA":
            continue
        fetched, error = fetch_with_retries(
            lambda: fetch_yahoo_dividends(spec.lookup_id, start)
        )
        if error:
            failures.append(f"{spec.lookup_id}: dividends: {error}")
            continue
        events[spec.lookup_id] = [
            event for event in fetched if event.ex_date <= run.today.isoformat()
        ]
    return events, failures


def rebuild_dividend_rows(run, history, distributions, events, issuers, *, start=None):
    """Return what --backfill-dividends makes of the history, fetching nothing.

    For each YA instrument that fetched, its `YA` rows from `start` (all of
    them without one) are replaced by `events`, and where its issuer's page
    fetched its issuer rows too, the table being applied last; one whose
    fetch failed keeps every row. An instrument with no Yahoo route has its
    issuer rows rebuilt alone (rebuild_issuer_rows). The `config` rows of
    `distributions` are merged last.

    Args:
        run: The DividendRun
        history: dividends_history.csv rows keyed on (Fund, ExDate); not changed
        distributions: Distribution lines from distributions.txt
        events: fetch_rebuild_events' lookup identifier -> DividendEvents
        issuers: The run's IssuerResults
        start: Inclusive ISO date to rebuild from, None for everything

    Returns:
        (the rebuilt history, the BackfillEntry of each identifier, lookup
        identifier -> the DeclaredDividend its issuer announced)
    """
    history = dict(history)
    entries, declared = [], {}

    for spec in run.universe.specs:
        table = issuers.tables.get(spec.lookup_id)
        if spec.source != "YA":
            if spec.lookup_id in issuers.requested:
                history, items, announced = rebuild_issuer_rows(
                    run, history, spec, table, start
                )
                entries.extend(items)
                declared.update(announced)
            continue

        fetched = events.get(spec.lookup_id)
        owned = ("YA",) if table is None else ("YA",) + DIVIDEND_SOURCE_CODES

        for identifier in spec.publish_ids:
            existing = [key for key in history if key[0] == identifier]
            if fetched is None:
                entries.append(BackfillEntry.failed(identifier, existing))
                continue

            doomed = [
                key
                for key in existing
                if history[key].source in owned and key[1] >= (start or "")
            ]
            for key in doomed:
                del history[key]
            merge_dividend_rows(
                history,
                (
                    DividendRow(identifier, e.ex_date, "", e.amount, e.currency, "YA")
                    for e in fetched
                ),
            )
            entries.append(
                BackfillEntry.rebuilt(
                    identifier,
                    before=len(existing),
                    deleted=len(doomed),
                    retained=len(existing) - len(doomed),
                    inserted=[(e.ex_date, e.currency) for e in fetched],
                )
            )

        tables = {} if table is None else {spec.lookup_id: table}
        history, announced = merge_issuer_tables(run, history, tables, start)
        declared.update(announced)

    merge_dividend_rows(history, config_history_rows(run, distributions))
    return history, entries, declared


def backfill_dividends(
    universe, distributions, start=None, data_dir=None, today=None, sources=()
):
    """Rebuild the source rows of dividends_history.csv from the sources.

    For each YA instrument that fetches, its `YA` rows from `start` (all of
    them without one) are replaced by what Yahoo reports now, so a dividend
    Yahoo dropped or re-dated goes; where the issuer's page also fetched, its
    `IS` rows are replaced too and the issuer's table is applied last. An
    instrument with no Yahoo route (an FT-priced fund) has its `IS` rows
    rebuilt alone. `config` rows are the owner's and stay, and an instrument
    that fails keeps everything it had. The upcoming file is then rebuilt from
    the new history (no calendar lookup: it keeps its declared rows, and takes
    the issuers' announced ones).

    Args:
        universe: The funds.txt instruments as a Universe (built once in main())
        distributions: Distribution lines from distributions.txt
        start: Inclusive ISO date to rebuild from, None for everything
        data_dir: Directory for output files (default: DATA_DIR)
        today: The run date (default: today)
        sources: DividendSource lines from dividend_sources.txt

    Returns:
        BackfillReport
    """
    run = DividendRun.prepare(universe, data_dir, today)
    os.makedirs(run.data_dir, exist_ok=True)
    report = BackfillReport()
    issuers = collect_issuer_tables(run, sources)
    events, failures = fetch_rebuild_events(run, start)
    report.failures.extend(issuers.failures + failures)

    stored = read_dividend_history(run.data_dir)
    history, entries, declared = rebuild_dividend_rows(
        run, stored, distributions, events, issuers, start=start
    )
    report.entries.extend(entries)
    write_dividend_history(list(history.values()), run.data_dir)
    publish_upcoming(run, distributions, history, declared)
    return report


# ===========================================================================
# UK CPI
# ===========================================================================


# SPEC-013 (#91): the UK consumer price index, published beside the prices so
# Portfolio Tracker can show real returns. One ONS series, one request a run.
UK_CPI_FILE = "uk_cpi.csv"
UK_CPI_HEADER = ["Month", "Index", "Series", "AsOf"]
UK_CPI_SERIES = "D7BT"  # CPI INDEX 00: ALL ITEMS 2015=100
UK_CPI_START = "2015-01"
UK_CPI_URL = (
    "https://www.ons.gov.uk/economy/inflationandpriceindices/"
    "timeseries/d7bt/mm23/data"
)
UK_CPI_HEADERS = {"User-Agent": BROWSER_USER_AGENT, "Accept": "application/json"}
UK_CPI_INDEX_PATTERN = re.compile(r"\d+(?:\.\d+)?")
MONTH_NUMBERS = {
    name: number
    for number, name in enumerate(
        (
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ),
        start=1,
    )
}


class UkCpiResults:
    """The day's CPI update: `failures` holds the "uk_cpi: <error>" lines."""

    def __init__(self, failures=None):
        self.failures = failures or []


def next_month(month):
    """Return the 'YYYY-MM' after a 'YYYY-MM'."""
    year, number = int(month[:4]), int(month[5:])
    year, number = (year + 1, 1) if number == 12 else (year, number + 1)
    return f"{year:04d}-{number:02d}"


def parse_ons_cpi(text):
    """Read the ONS D7BT time-series JSON into {'YYYY-MM': index text}.

    The index is kept as the ONS words it (no float round trip). Months before
    UK_CPI_START are dropped, and a month listed with no value, which the ONS
    does before it publishes it, is absent. The response is refused, so the
    last published file stays, when it is not the D7BT series, has no months,
    no longer reaches back to UK_CPI_START, skips or repeats a month, or holds
    an index that is not a positive plain decimal.

    Returns:
        dict, oldest month first

    Raises:
        ValueError: the response is not what the endpoint has always given
    """
    data = json.loads(text)
    description = data.get("description") if isinstance(data, dict) else None
    series = description.get("cdid") if isinstance(description, dict) else None
    if series != UK_CPI_SERIES:
        raise ValueError(f"ONS response is not series {UK_CPI_SERIES}: {series!r}")
    entries = data.get("months")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"ONS response for {UK_CPI_SERIES} has no months")

    index = {}
    seen = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError(f"ONS month entry is not an object: {entry!r}")
        number = MONTH_NUMBERS.get(entry.get("month"))
        year = str(entry.get("year", ""))
        if number is None or not re.fullmatch(r"\d{4}", year):
            raise ValueError(f"ONS month not recognised: {entry.get('date')!r}")
        month = f"{year}-{number:02d}"
        if month in seen:
            raise ValueError(f"ONS lists {month} twice")
        seen.add(month)
        if month < UK_CPI_START:
            continue
        value = str(entry.get("value", "")).strip()
        if not value:
            continue
        if not UK_CPI_INDEX_PATTERN.fullmatch(value) or decimal.Decimal(value) <= 0:
            raise ValueError(f"ONS index for {month} is not a number: {value!r}")
        index[month] = value

    if UK_CPI_START not in index:
        raise ValueError(f"ONS series does not reach back to {UK_CPI_START}")
    month, last = UK_CPI_START, max(index)
    while month < last:
        month = next_month(month)
        if month not in index:
            raise ValueError(f"ONS series has no value for {month}")
    return dict(sorted(index.items()))


def fetch_uk_cpi():
    """Fetch the D7BT time series: one plain GET, once a run.

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    response = http_get(UK_CPI_URL, headers=UK_CPI_HEADERS)
    return parse_ons_cpi(response.text)


def read_uk_cpi(data_dir):
    """Read uk_cpi.csv keyed on Month; a missing file is an empty series."""
    return read_keyed_csv(
        os.path.join(data_dir, UK_CPI_FILE), UK_CPI_HEADER, lambda row: row[0] or None
    )


def write_uk_cpi(rows, data_dir):
    """Write uk_cpi.csv sorted by month."""
    write_sorted_csv(
        os.path.join(data_dir, UK_CPI_FILE), UK_CPI_HEADER, rows, key=lambda row: row[0]
    )


def update_uk_cpi(data_dir=None, today=None):
    """Publish the UK CPI index as uk_cpi.csv (Month,Index,Series,AsOf).

    Every month the ONS gives replaces the stored one, which is how a revision
    lands. AsOf is the date the row was last published or revised: a new or
    changed month takes the run date, an unchanged one keeps its date, so a
    run that reads the same numbers leaves the file byte-identical. A stored
    month the response lacks is kept. A fetch that fails, or a response that
    has changed, leaves the last published file untouched and is listed in
    `failures`.

    Args:
        data_dir: Directory for the output file (default: DATA_DIR)
        today: The run date (default: today)

    Returns:
        UkCpiResults
    """
    if data_dir is None:
        data_dir = DATA_DIR
    today = today or datetime.date.today()

    index, error = fetch_with_retries(fetch_uk_cpi)
    if error:
        return UkCpiResults(failures=[f"uk_cpi: {error}"])

    rows = read_uk_cpi(data_dir)
    for month, value in index.items():
        stored = rows.get(month)
        if stored is None or stored[1:3] != [value, UK_CPI_SERIES]:
            rows[month] = [month, value, UK_CPI_SERIES, today.isoformat()]
    write_uk_cpi(list(rows.values()), data_dir)
    return UkCpiResults()


# ===========================================================================
# UK Bank Rate
# ===========================================================================


# SPEC-014 (#93): the Bank of England Bank Rate, published beside the UK CPI as
# the risk-free rate for Portfolio Tracker's Sharpe ratio. The Bank's database
# CSV routes are disallowed by its robots.txt, so the rate history page is read
# instead: one request a run.
UK_BANK_RATE_FILE = "uk_bank_rate.csv"
UK_BANK_RATE_HEADER = ["Month", "Rate", "Series", "AsOf"]
UK_BANK_RATE_SERIES = "UK_BANK_RATE"
UK_BANK_RATE_START = "2015-01"
UK_BANK_RATE_URL = "https://www.bankofengland.co.uk/boeapps/database/Bank-Rate.asp"
UK_BANK_RATE_HEADERS = {"User-Agent": BROWSER_USER_AGENT, "Accept": "text/html"}
UK_BANK_RATE_TABLE_ID = "stats-table"
UK_BANK_RATE_DATE_PATTERN = re.compile(r"(\d{2}) ([A-Z][a-z]{2}) (\d{2})")
UK_BANK_RATE_PATTERN = re.compile(r"\d+(?:\.\d+)?")
MONTH_ABBREVIATIONS = {name[:3]: number for name, number in MONTH_NUMBERS.items()}


class UkBankRateResults:
    """The day's Bank Rate update; `failures` holds "uk_bank_rate: <error>" lines."""

    def __init__(self, failures=None):
        self.failures = failures or []


class BankRateTable(HTMLParser):
    """Collect the rows of the Bank Rate history table as lists of cell text."""

    def __init__(self, table_id):
        super().__init__()
        self.table_id = table_id
        self.found = False
        self.rows = []
        self._depth = 0
        self._cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            if self._depth:
                self._depth += 1
            elif dict(attrs).get("id") == self.table_id:
                self.found = True
                self._depth = 1
        elif self._depth == 1 and tag == "tr":
            self.rows.append([])
        elif self._depth == 1 and tag in ("td", "th") and self.rows:
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "table" and self._depth:
            self._depth -= 1
        elif self._depth == 1 and tag in ("td", "th") and self._cell is not None:
            self.rows[-1].append("".join(self._cell).strip())
            self._cell = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def parse_boe_bank_rate(text, today=None):
    """Read the Bank Rate history page into [(date, rate text)], oldest first.

    The page lists every change of the Bank Rate, newest first, back to 1975,
    with two-digit years: a year is 20yy unless that date is after `today`,
    then 19yy. The rate is kept as the Bank words it (no float round trip).
    The whole table is returned because the rate in force at the start of
    UK_BANK_RATE_START is a change from years earlier. The page is refused, so
    the last published file stays, when it has no table or no rows, holds a
    date or rate that does not parse, lists a date twice, or does not reach
    back to a change in force on the day before UK_BANK_RATE_START.

    Returns:
        list of (datetime.date, str), oldest first

    Raises:
        ValueError: the page is not what the site has always served
    """
    today = today or datetime.date.today()
    table = BankRateTable(UK_BANK_RATE_TABLE_ID)
    table.feed(text)
    if not table.found:
        raise ValueError(f"Bank Rate page has no table {UK_BANK_RATE_TABLE_ID!r}")

    changes = {}
    for row in table.rows:
        if row == ["Date Changed", "Rate"]:
            continue
        if len(row) != 2:
            raise ValueError(f"Bank Rate row is not a date and a rate: {row!r}")
        match = UK_BANK_RATE_DATE_PATTERN.fullmatch(row[0])
        if match is None or match.group(2) not in MONTH_ABBREVIATIONS:
            raise ValueError(f"Bank Rate date not recognised: {row[0]!r}")
        day, month, year = (
            int(match.group(1)),
            MONTH_ABBREVIATIONS[match.group(2)],
            2000 + int(match.group(3)),
        )
        try:
            when = datetime.date(year, month, day)
            if when > today:
                when = datetime.date(year - 100, month, day)
        except ValueError:
            raise ValueError(f"Bank Rate date not recognised: {row[0]!r}") from None
        if not UK_BANK_RATE_PATTERN.fullmatch(row[1]):
            raise ValueError(f"Bank Rate for {when} is not a number: {row[1]!r}")
        if when in changes:
            raise ValueError(f"Bank Rate lists {when} twice")
        changes[when] = row[1]

    if not changes:
        raise ValueError("Bank Rate page has no changes")
    before = datetime.date.fromisoformat(
        f"{UK_BANK_RATE_START}-01"
    ) - datetime.timedelta(days=1)
    if min(changes) > before:
        raise ValueError(f"Bank Rate history does not reach back to {before}")
    return sorted(changes.items())


def uk_bank_rate_by_month(changes, today):
    """Return {'YYYY-MM': rate text}, the Bank Rate in force at each month end.

    Every month from UK_BANK_RATE_START to the month of `today` has a row: the
    rate of the newest change dated on or before the month's last day (for the
    current month, on or before `today`, since the month has not ended). A
    month with no change repeats the rate in force, so the series has no gap.
    `changes` must reach back to a change in force before the first month.
    """
    rates = {}
    month = UK_BANK_RATE_START
    last = today.strftime("%Y-%m")
    while month <= last:
        following = next_month(month)
        month_end = datetime.date.fromisoformat(f"{following}-01") - datetime.timedelta(
            days=1
        )
        cut = min(month_end, today)
        in_force = [rate for when, rate in changes if when <= cut]
        if not in_force:
            raise ValueError(f"Bank Rate history has no rate in force for {month}")
        rates[month] = in_force[-1]
        month = following
    return rates


def fetch_uk_bank_rate():
    """Fetch the Bank Rate history page: one plain GET, once a run.

    Raises:
        Exception: transport, status and format errors propagate so
            fetch_with_retries can retry them
    """
    response = http_get(UK_BANK_RATE_URL, headers=UK_BANK_RATE_HEADERS)
    return parse_boe_bank_rate(response.text)


def read_uk_bank_rate(data_dir):
    """Read uk_bank_rate.csv keyed on Month; a missing file is an empty series."""
    return read_keyed_csv(
        os.path.join(data_dir, UK_BANK_RATE_FILE),
        UK_BANK_RATE_HEADER,
        lambda row: row[0] or None,
    )


def write_uk_bank_rate(rows, data_dir):
    """Write uk_bank_rate.csv sorted by month."""
    write_sorted_csv(
        os.path.join(data_dir, UK_BANK_RATE_FILE),
        UK_BANK_RATE_HEADER,
        rows,
        key=lambda row: row[0],
    )


def update_uk_bank_rate(data_dir=None, today=None):
    """Publish the Bank Rate as uk_bank_rate.csv (Month,Rate,Series,AsOf).

    Every month derived from the Bank's page replaces the stored one, which is
    how a changed rate lands. AsOf is the date the row was first published or
    last changed: a new or changed month takes the run date, an unchanged one
    keeps its date, so a run that reads the same numbers leaves the file
    byte-identical. A stored month the derivation lacks is kept. A fetch that
    fails, or a page that has changed, leaves the last published file
    untouched and is listed in `failures`.

    Args:
        data_dir: Directory for the output file (default: DATA_DIR)
        today: The run date (default: today)

    Returns:
        UkBankRateResults
    """
    if data_dir is None:
        data_dir = DATA_DIR
    today = today or datetime.date.today()

    def fetch_months():
        return uk_bank_rate_by_month(fetch_uk_bank_rate(), today)

    rates, error = fetch_with_retries(fetch_months)
    if error:
        return UkBankRateResults(failures=[f"uk_bank_rate: {error}"])

    rows = read_uk_bank_rate(data_dir)
    for month, value in rates.items():
        stored = rows.get(month)
        if stored is None or stored[1:3] != [value, UK_BANK_RATE_SERIES]:
            rows[month] = [month, value, UK_BANK_RATE_SERIES, today.isoformat()]
    write_uk_bank_rate(list(rows.values()), data_dir)
    return UkBankRateResults()


# ===========================================================================
# Daily summary
# ===========================================================================


STALE_AFTER_DAYS = 4
SUMMARY_HEADER = [
    "Name",
    "Aliases",
    "Currency",
    "NewDate",
    "New",
    "OldDate",
    "Old",
    "Delta",
    "PctDelta",
    "AgeDays",
    "Stale",
    "Failed",
]


class SummaryRow(NamedTuple):
    """One instrument's or pair's movement for the day."""

    name: str
    aliases: tuple
    currency: str
    new_date: str
    new: str
    old_date: str
    old: str
    delta: str
    pct_delta: str
    age_days: int
    stale: bool
    failed: bool


def format_decimal(value, places=None):
    """Render a Decimal without exponent notation or trailing noise."""
    if places is not None:
        text = f"{value:.{places}f}"
    else:
        text = format(value.normalize(), "f")
    return text


def compare_values(new_text, old_text, places=None):
    """Return (delta, percent delta) as strings for two stored values.

    Uses Decimal so that 7.15 - 7.09 is exactly 0.06 rather than the binary
    float 0.0600000000000005. An old value of zero yields no percentage
    instead of a division error, and a stored value that is not a number (the
    files once recorded "N/A") yields neither, since the summary reads the
    history as stored.
    """
    try:
        new_value = decimal.Decimal(new_text)
        old_value = decimal.Decimal(old_text)
    except decimal.InvalidOperation:
        return "", ""

    delta = new_value - old_value
    delta_text = format_decimal(delta, places)

    if old_value == 0:
        return delta_text, ""

    percent = (delta / old_value) * 100
    return delta_text, f"{percent:+.2f}"


def summarise_series(name, aliases, rows, failures, run_date, places=None):
    """Build one SummaryRow from an instrument's dated rows.

    `old` is the price on the previous **distinct** price date, never the
    calendar day before: funds, LSE, US and HK instruments keep different
    calendars, and fund NAVs arrive a day later than exchange prices.
    """
    failed = any(name in failure for failure in failures)
    ordered = sorted(rows, key=lambda row: row[1])

    if not ordered:
        return SummaryRow(name, aliases, "", "", "", "", "", "", "", 0, False, True)

    newest = ordered[-1]
    previous = ordered[-2] if len(ordered) > 1 else None
    currency = newest[3] if len(newest) > 3 else ""

    delta, pct_delta = ("", "")
    if previous is not None:
        delta, pct_delta = compare_values(newest[2], previous[2], places)

    age_days = (
        datetime.date.fromisoformat(run_date) - datetime.date.fromisoformat(newest[1])
    ).days

    return SummaryRow(
        name=name,
        aliases=aliases,
        currency=currency,
        new_date=newest[1],
        new=newest[2],
        old_date=previous[1] if previous is not None else "",
        old=previous[2] if previous is not None else "",
        delta=delta,
        pct_delta=pct_delta,
        age_days=age_days,
        stale=age_days > STALE_AFTER_DAYS,
        failed=failed,
    )


def group_by_name(rows):
    """Group stored rows by their first cell, the fund or pair, in file order."""
    groups = {}
    for row in rows:
        groups.setdefault(row[0], []).append(row)
    return groups


def build_price_summary(history_rows, specs, failures, run_date):
    """Summarise each configured instrument's latest movement.

    An aliased instrument is reported once, under its lookup identifier, since
    its aliases carry an identical series by construction.
    """
    by_fund = group_by_name(history_rows)

    rows = []
    for entry in specs:
        # Accept plain (source, identifier) pairs as collect_prices() does.
        spec = as_fund_spec(entry)
        rows.append(
            summarise_series(
                spec.lookup_id,
                tuple(spec.aliases),
                by_fund.get(spec.lookup_id, []),
                failures,
                run_date,
            )
        )
    return rows


def build_fx_summary(fx_rows, pairs, failures, run_date):
    """Summarise each currency pair's latest movement."""
    by_pair = group_by_name(fx_rows)

    return [
        summarise_series(
            pair,
            (),
            by_pair.get(pair, []),
            failures,
            run_date,
            places=FX_RATE_DECIMALS,
        )
        for pair in pairs
    ]


class DividendSummaryRow(NamedTuple):
    """One dividend that is new, or newly dated, in today's run."""

    name: str
    aliases: tuple
    ex_date: str
    pay_date: str
    amount: str
    currency: str
    status: str


def build_dividend_summary(previous, upcoming, universe):
    """List the upcoming dividends that are news today (SPEC-010).

    A row is news when its (Fund, ExDate) was not in the previous file or its
    pay date or status changed: a new ex-date, a pay date appearing, an
    estimate turning into a declared dividend. A different amount alone is
    not. An aliased instrument is reported once, under its lookup identifier,
    as in the price table.

    Args:
        previous: The previous run's dividends_upcoming.csv rows (UpcomingRow)
        upcoming: Today's rows
        universe: The configured instruments (Universe)
    """
    before = {(row.fund, row.ex_date): (row.pay_date, row.status) for row in previous}
    rows = []
    for spec in universe.specs:
        for row in sorted(upcoming, key=lambda row: row.ex_date):
            if row.fund != spec.lookup_id:
                continue
            if before.get((row.fund, row.ex_date)) == (row.pay_date, row.status):
                continue
            rows.append(
                DividendSummaryRow(
                    spec.lookup_id,
                    tuple(spec.aliases),
                    row.ex_date,
                    row.pay_date,
                    row.amount,
                    row.currency,
                    row.status,
                )
            )
    return rows


def dividend_table(rows):
    """Render the Dividends section's lines: a table, or None when empty."""
    if not rows:
        return ["None"]

    lines = [
        "| Name | Ex-date | Pay date | Amount | Ccy | Status |",
        "|---|---|---|---|---|---|",
    ]
    for row in rows:
        cells = [
            display_name(row.name, row.aliases),
            row.ex_date,
            row.pay_date or "-",
            row.amount or "-",
            row.currency or "-",
            row.status,
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def display_name(name, aliases):
    """Return an instrument's name with its aliases, as the tables show it."""
    return f"{name} ({', '.join(aliases)})" if aliases else name


def summary_table(rows, value_label, include_currency):
    """Render one Markdown table of summary rows."""
    columns = ["Name"]
    if include_currency:
        columns.append("Ccy")
    columns += [f"{value_label} date", "New", "Old", "Delta", "% Delta"]

    lines = [
        "| " + " | ".join(columns) + " |",
        "|" + "|".join(["---"] * len(columns)) + "|",
    ]

    for row in rows:
        name = display_name(row.name, row.aliases)
        if row.failed:
            name += " !"
        elif row.stale:
            name += " ~"

        cells = [name]
        if include_currency:
            cells.append(row.currency or "-")
        cells += [
            row.new_date or "-",
            row.new or "-",
            row.old or "-",
            row.delta or "-",
            row.pct_delta or "-",
        ]
        lines.append("| " + " | ".join(cells) + " |")

    return lines


def render_summary_markdown(
    price_rows, fx_rows, run_date, dividend_rows=None, attention=None
):
    """Render the day's movements for reading directly on GitHub.

    `dividend_rows` (DividendSummaryRow, possibly none) adds a Dividends
    section; without it the output is what it was before dividends existed.
    `attention` holds further Attention lines, Markdown without the bullet:
    a close the newest-bar guard held back, a pay-date source, the CPI or the
    Bank Rate that could not be read.
    """
    lines = [f"# Daily Price Summary - {run_date}", ""]

    lines += ["## Prices", ""]
    lines += summary_table(price_rows, "Price", include_currency=True)

    if fx_rows:
        lines += [
            "",
            "## FX (GBP per 1 unit of foreign currency)",
            "",
        ]
        lines += summary_table(fx_rows, "Rate", include_currency=False)

    if dividend_rows is not None:
        lines += ["", "## Dividends", ""]
        lines += dividend_table(dividend_rows)

    attention_rows = [row for row in price_rows + fx_rows if row.stale or row.failed]
    lines += ["", "## Attention", ""]
    if attention_rows:
        for row in attention_rows:
            reason = (
                "no price obtained this run"
                if row.failed
                else (f"stale: last price {row.age_days} days ago")
            )
            lines.append(f"- **{row.name}**: {reason}")
    for line in attention or []:
        lines.append(f"- {line}")
    if not attention_rows and not attention:
        lines.append("None")

    movers = [
        row
        for row in price_rows + fx_rows
        if row.pct_delta and not row.stale and not row.failed
    ]
    movers.sort(key=lambda row: abs(decimal.Decimal(row.pct_delta)), reverse=True)
    lines += ["", "## Biggest movers", ""]
    if movers:
        for row in movers[:5]:
            lines.append(f"- **{row.name}**: {row.pct_delta}%")
    else:
        lines.append("None")

    lines.append("")
    lines.append(
        "Legend: `!` no price this run, `~` stale. "
        "Percent changes are unit-independent; absolute deltas are in the "
        "instrument's own currency."
    )
    return "\n".join(lines) + "\n"


def write_summary(
    price_rows, fx_rows, run_date, data_dir=None, dividend_rows=None, attention=None
):
    """Write the daily summary as CSV and Markdown.

    The CSV has one row per instrument and a header consumers read, so the
    Dividends section and the further `attention` lines go in the Markdown
    only.

    Past summaries stay recoverable from git history and can be recomputed
    from prices_history.csv, so no dated archive is kept.
    """
    if data_dir is None:
        data_dir = DATA_DIR

    os.makedirs(data_dir, exist_ok=True)

    # A SummaryRow is a tuple in SUMMARY_HEADER's order; only the aliases
    # need rendering, as the identifiers joined by ";".
    with open_for_write(os.path.join(data_dir, "daily_summary.csv")) as file:
        writer = csv_writer(file)
        writer.writerow(SUMMARY_HEADER)
        for row in price_rows + fx_rows:
            writer.writerow(row._replace(aliases=";".join(row.aliases)))

    markdown = render_summary_markdown(
        price_rows, fx_rows, run_date, dividend_rows, attention
    )
    with open_for_write(
        os.path.join(data_dir, "daily_summary.md"), encoding="utf-8"
    ) as file:
        file.write(markdown)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as file:
            file.write(markdown)


# ===========================================================================
# Command line
# ===========================================================================


def validate_iso_date(value, flag):
    """Return an error message when `value` is not a YYYY-MM-DD date, else None."""
    if re.match(r"^\d{4}-\d{2}-\d{2}$", value):
        try:
            datetime.date.fromisoformat(value)
            return None
        except ValueError:
            pass

    return f"Invalid {flag} date format. Use YYYY-MM-DD"


def validate_start_date(value, flag="--from", now=None):
    """Return an error message for an unusable start date, else None.

    `flag` names the option in the message: the rebuilds take --from, the
    history export --start (the two are one argument). A date after now's
    (default: the current time) is in the future.
    """
    error = validate_iso_date(value, flag)
    if error:
        return error

    now = utc_now(now)
    if datetime.date.fromisoformat(value) > now.date():
        return f"{flag} date is in the future"

    return None


MODE_FLAGS = (
    ("--backfill", "backfill"),
    ("--import-closed", "import_closed"),
    ("--backfill-dividends", "backfill_dividends"),
    ("--history", "history"),
)


def validate_one_mode(args):
    """Return an error message when more than one mode is asked for, else None.

    Checked first, before any mode's own arguments, so no combination runs
    whichever mode main() happens to dispatch first.
    """
    chosen = [flag for flag, name in MODE_FLAGS if getattr(args, name)]
    if len(chosen) > 1:
        return f"{' and '.join(chosen)} cannot be combined: one mode at a time"
    return None


def validate_daily_options(args):
    """Return an error message for a misused daily-run option, else None.

    A rebuild, an import or an export takes neither option: it would be
    ignored there, so it is refused.
    """
    given = []
    if args.no_browser:
        given.append("--no-browser")
    if args.data_dir is not None:
        given.append("--data-dir")
    if given and any(getattr(args, name) for _, name in MODE_FLAGS):
        return f"{' and '.join(given)} can only be used with the daily run"
    if args.data_dir == "":
        return "--data-dir needs a directory"
    return None


def validate_backfill_args(args, now=None):
    """Return an error message for an invalid backfill invocation, else None."""
    if not args.backfill:
        return None

    if not args.start:
        return "--from is required when using --backfill"

    return validate_start_date(args.start, now=now)


def validate_dividend_backfill_args(args, now=None):
    """Return an error message for an invalid dividend rebuild, else None."""
    if not args.backfill_dividends:
        return None

    return validate_start_date(args.start, now=now) if args.start else None


def validate_history_args(args, now=None):
    """Return an error message for an invalid --history export, else None.

    Checked before any network call, like the rebuilds: the window must be
    two well-formed dates, start not in the future and end not before start.
    """
    if not args.history:
        return None

    if not args.start:
        return "--start is required when using --history"

    error = validate_start_date(args.start, "--start", now=now)
    if error:
        return error

    if args.end:
        error = validate_iso_date(args.end, "--end")
        if error:
            return error
        if args.end < args.start:
            return "--end date is before --start"

    return None


def parse_arguments(args=None):
    """Parse command-line arguments.

    Args:
        args: List of arguments to parse (for testing). If None, uses sys.argv.

    Returns:
        Parsed arguments namespace
    """
    parser = argparse.ArgumentParser(
        description="Fund Price Scraper with Historical Data Support",
        epilog="Examples:\n"
        "  Normal mode: python scrape_fund_price.py\n"
        "  Historical: python scrape_fund_price.py --history AAPL\n"
        "              --start 2024-01-01 --end 2024-12-31\n"
        "  Backfill:   python scrape_fund_price.py --backfill --from 2021-12-01\n"
        "  Closed:     python scrape_fund_price.py --import-closed\n"
        "  Dividends:  python scrape_fund_price.py --backfill-dividends\n"
        "              (optionally --from 2021-12-01)\n"
        "  Elsewhere:  python scrape_fund_price.py --no-browser --data-dir out",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--history",
        type=str,
        metavar="SYMBOL",
        help="Symbol to fetch historical data for (e.g., AAPL, MSFT)",
    )
    parser.add_argument(
        "--start",
        type=str,
        metavar="YYYY-MM-DD",
        help="Start date in YYYY-MM-DD format (required with --history)",
    )
    parser.add_argument(
        "--end",
        type=str,
        metavar="YYYY-MM-DD",
        help="End date in YYYY-MM-DD format (optional, defaults to today)",
    )
    parser.add_argument(
        "--backfill",
        action="store_true",
        help="Rebuild stored history from source data (requires --from)",
    )
    parser.add_argument(
        "--import-closed",
        action="store_true",
        help="Import one-off history for the instruments in closed_holdings.txt",
    )
    parser.add_argument(
        "--backfill-dividends",
        action="store_true",
        help="Rebuild the Yahoo rows of the dividend history (--from is optional)",
    )
    parser.add_argument(
        "--from",
        dest="start",
        type=str,
        metavar="YYYY-MM-DD",
        help="Alias for --start; the date to rebuild history from",
    )
    parser.add_argument(
        "--data-dir",
        type=str,
        metavar="DIR",
        help=f"Directory the daily run reads and writes (default: {DATA_DIR})",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Daily run without the FT scraping fallback; Playwright is not needed",
    )

    return parser.parse_args(args)


class HistoryReport:
    """What a --history export wrote: one symbol, one window, one file."""

    def __init__(self, symbol, path):
        self.symbol = symbol
        self.path = path
        self.rows = []
        self.failures = []

    def to_markdown(self):
        """Render the report for stdout and the Actions job summary."""
        lines = [
            "| Symbol | Rows | First | Last | Ccy | File |",
            "|---|---:|---|---|---|---|",
        ]
        if self.rows:
            lines.append(
                f"| {self.symbol} | {len(self.rows)} | {self.rows[0][1]} "
                f"| {self.rows[-1][1]} | {self.rows[0][3] or '-'} | {self.path} |"
            )
        else:
            lines.append(f"| {self.symbol} | 0 | - | - | - | - |")

        if self.failures:
            lines += ["", "**Failures**", ""]
            lines += [f"- {failure}" for failure in self.failures]

        return "\n".join(lines)


def fetch_historical_data(symbol, start_date, end_date=None, data_dir=None, now=None):
    """Export one symbol's dated closes from Yahoo as a CSV of its own.

    The --history mode, on the daily run's own path: the bars come from
    Yahoo through scrape_fund_quotes and fetch_with_retries, so each row is
    dated as Yahoo dates it, carries the currency and is formatted without
    float noise, exactly as prices_history.csv would store it. Nothing else
    is touched: not prices_history.csv, not latest_prices.csv, no .price file.

    Args:
        symbol: Yahoo ticker (e.g. "AAPL", "IDTG.L")
        start_date: Inclusive ISO start date
        end_date: Inclusive ISO end date, or None for up to the latest bar
        data_dir: Output directory (default: DATA_DIR)
        now: Aware datetime sessions are judged by, whose date names an
            open window (default: the current time)

    Returns:
        HistoryReport. `path` is history_<symbol>_<start>_<end>.csv under
        `data_dir` (now's date standing in for a missing end) and `rows`
        the [symbol, date, price, currency] rows written. A symbol that
        fails after the retries, or returns no bars at all (Yahoo answers an
        unknown ticker with an empty frame), is on `failures` and no file is
        written.
    """
    if data_dir is None:
        data_dir = DATA_DIR
    now = utc_now(now)

    end_text = end_date or now.date().isoformat()
    path = os.path.join(data_dir, f"history_{symbol}_{start_date}_{end_text}.csv")
    report = HistoryReport(symbol, path)

    # Inclusive at both ends, as closed_holdings.txt windows are; the
    # dispatch asks Yahoo for the day after.
    quotes, error = fetch_with_retries(
        lambda: scrape_fund_quotes("YA", symbol, start_date, end_date, now=now)
    )
    if error is None and not quotes:
        error = f"no prices between {start_date} and {end_text}"
    if error:
        report.failures.append(f"{symbol}: {error}")
        return report

    report.rows = [PriceRow(symbol, *quote) for quote in quotes]
    os.makedirs(data_dir, exist_ok=True)
    with open_for_write(path) as file:
        writer = csv_writer(file)
        writer.writerow(PRICE_HISTORY_HEADER)
        writer.writerows(report.rows)

    return report


def publish_report(report, heading):
    """Print a mode's report, add it to the Actions job summary, fail on failures.

    Shared by the rebuilds, the import and the history export. In Actions
    the report also goes under `heading` on the run page, through the job
    summary file the runner names; elsewhere stdout is all there is. The
    exit comes last, so everything the mode wrote is reported before the
    job goes red.

    Args:
        report: Anything with to_markdown() and a failures list
        heading: The job-summary section title, without the "## "

    Raises:
        SystemExit(1) when the report has failures
    """
    summary = report.to_markdown()
    print(summary)

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        with open(step_summary, "a", encoding="utf-8") as file:
            file.write(f"## {heading}\n\n{summary}\n")

    if report.failures:
        raise SystemExit(1)


def attention_line(text):
    """Render an "<identifier>: <message>" note as an Attention line."""
    name, _, message = text.partition(": ")
    return f"**{name}**: {message}"


def main(argv=None, now=None):
    """Run the scraper in the mode `argv` selects (sys.argv when None).

    `now` (default: the current time) is read once and handed to every step,
    so a run judges sessions, windows and its own date by one instant.
    """
    args = parse_arguments(argv)
    now = utc_now(now)

    error = validate_one_mode(args) or validate_daily_options(args)
    if error:
        print(f"Error: {error}")
        raise SystemExit(2)

    if args.backfill:
        error = validate_backfill_args(args, now=now)
        if error:
            print(f"Error: {error}")
            raise SystemExit(2)

        specs = read_fund_specs(FUNDS_FILE)
        report = backfill_prices(specs, args.start, now=now)
        # The rates are rebuilt from the same date, into the same report.
        pairs = read_fx_pairs()
        if pairs:
            report.extend(backfill_fx(pairs, args.start, now=now))
        # Everything obtainable has been written before signalling failure.
        publish_report(report, f"Backfill from {args.start}")
        return

    if args.import_closed:
        report = import_closed_holdings(
            read_closed_holdings(CLOSED_HOLDINGS_FILE), now=now
        )
        publish_report(report, "Closed-holding import")
        return

    if args.backfill_dividends:
        error = validate_dividend_backfill_args(args, now=now)
        if error:
            print(f"Error: {error}")
            raise SystemExit(2)

        universe = Universe.from_specs(read_fund_specs(FUNDS_FILE))
        distributions = read_distributions(
            DISTRIBUTIONS_FILE, configured_identifiers(universe)
        )
        sources = read_dividend_sources(DIVIDEND_SOURCES_FILE, universe)
        report = backfill_dividends(
            universe, distributions, args.start, today=now.date(), sources=sources
        )
        publish_report(report, f"Dividend rebuild from {args.start or 'the start'}")
        return

    if args.history:
        error = validate_history_args(args, now=now)
        if error:
            print(f"Error: {error}")
            raise SystemExit(2)

        report = fetch_historical_data(args.history, args.start, args.end, now=now)
        publish_report(
            report,
            f"History of {args.history} from {args.start} to {args.end or 'today'}",
        )
        return

    # Normal scraping mode
    data_dir = args.data_dir
    failures = []

    funds = read_fund_specs(FUNDS_FILE)
    universe = Universe.from_specs(funds)
    today = now.date()
    # Validated with funds.txt, before any network call.
    distributions = read_distributions(
        DISTRIBUTIONS_FILE, configured_identifiers(universe)
    )
    sources = read_dividend_sources(DIVIDEND_SOURCES_FILE, universe)

    # Each step below is isolated: a crash in one is recorded as a
    # failure and the rest still write their files, so the run exits
    # non-zero only after everything obtainable has been written.
    results = ScrapeResults()
    try:
        results = collect_prices(
            funds, data_dir=data_dir, now=now, use_browser=not args.no_browser
        )
        write_results(results, data_dir=data_dir, now=now)
    except Exception as error:
        results.failures.append(f"prices: {error}")
    failures.extend(results.failures)

    # FX is snapped after prices and written independently, so a problem
    # with one never costs the other a day of data.
    pairs = read_fx_pairs()
    fx_failures = []
    if pairs:
        fx_results = ScrapeResults()
        try:
            fx_results = collect_fx_rates(pairs, data_dir=data_dir, now=now)
            write_fx_results(fx_results, data_dir=data_dir)
        except Exception as error:
            fx_results.failures.append(f"fx: {error}")
        fx_failures = list(fx_results.failures)
        failures.extend(fx_failures)

    # Dividends are fetched and written independently too: a crash here
    # must not cost the day's price summary.
    try:
        dividends = update_dividends(
            universe,
            distributions,
            data_dir=data_dir,
            today=today,
            sources=sources,
        )
    except Exception as error:
        dividends = DividendResults(failures=[f"dividends: {error}"])
    failures.extend(dividends.failures)

    # The CPI index is its own file from its own source, so it is fetched
    # and written independently as well. It changes once a month and the last
    # published file stays, so a fetch that fails is an Attention line (#141);
    # a crash, such as a file that cannot be written, is still a failure.
    late_series = []
    try:
        late_series += update_uk_cpi(data_dir=data_dir, today=today).failures
    except Exception as error:
        failures.append(f"uk_cpi: {error}")

    # The Bank Rate is another file from another source, fetched and
    # written independently of the CPI, and reported by the same rule.
    try:
        late_series += update_uk_bank_rate(data_dir=data_dir, today=today).failures
    except Exception as error:
        failures.append(f"uk_bank_rate: {error}")

    # Built from what was just written, so it reflects a partial run too;
    # a day with failures is exactly when the summary is most useful.
    run_date = today.isoformat()
    stored_in = data_dir or DATA_DIR
    history = list(
        read_price_history(os.path.join(stored_in, "prices_history.csv")).values()
    )
    price_summary = build_price_summary(history, funds, results.failures, run_date)
    fx_summary = build_fx_summary(
        list(read_fx_rows(os.path.join(stored_in, "fx_history.csv")).values()),
        pairs,
        fx_failures,
        run_date,
    )
    # A red run means prices, rates or dividends are missing. A held-back
    # close, and a pay-date source, the CPI or the Bank Rate that could not be
    # read, need a reader, so they are Attention lines.
    attention = [held.attention() for held in results.held]
    attention += [attention_line(text) for text in dividends.attention + late_series]
    write_summary(
        price_summary,
        fx_summary,
        run_date,
        data_dir=data_dir,
        dividend_rows=dividends.summary,
        attention=attention,
    )

    if failures:
        for failure in failures:
            print(f"Error: {failure}")
        raise SystemExit(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    main()
