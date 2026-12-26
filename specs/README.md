# FundPrices Specifications

This directory contains all Spec Kit specifications for the FundPrices project.

> **Task tracking:** work items live in [GitHub Issues](https://github.com/joneswm/FundPrices/issues).
> Specs describe *what and how*; issues track *what still needs doing*. Reference the issue
> number from the spec, and close the issue when the spec ships.

## Specifications

Every spec below is complete and merged to `main`. `plan.md` and `tasks.md` are optional
for a small spec: SPEC-012 to SPEC-015 have only a `spec.md`, which carries
the plan.

### SPEC-015: Running the Scraper Beside a Consumer
**Status**: ✅ Complete
**Location**: [015-sidecar/](015-sidecar/)
**Description**: `--no-browser` and `--data-dir` for the daily run, and `sidecar/`, a container that runs it when another program asks and publishes the files in a directory.

### SPEC-014: Bank Rate Published Monthly
**Status**: ✅ Complete
**Location**: [014-uk-bank-rate/](014-uk-bank-rate/)
**Description**: Publish the Bank of England Bank Rate in force at each month end as `data/uk_bank_rate.csv` (`Month,Rate,Series,AsOf`), derived from the Bank's Bank Rate history page once a run, so Portfolio Tracker can show a Sharpe ratio (#93).

### SPEC-013: UK CPI Published Monthly
**Status**: ✅ Complete
**Location**: [013-uk-cpi/](013-uk-cpi/)
**Description**: Publish the ONS series D7BT (CPI index, 2015=100) monthly as `data/uk_cpi.csv` (`Month,Index,Series,AsOf`), read once a run, so Portfolio Tracker can show real returns (#91).

### SPEC-012: Pay Dates from Invesco, SSGA, Q4 Inc and etnet
**Status**: ✅ Complete
**Location**: [012-pay-date-sources/](012-pay-date-sources/)
**Description**: Four more issuer sources for `dividend_sources.txt`, wired as `IS` is: `IV` (Invesco, QQQ), `SS` (SSGA's workbook, GLTL.L), `Q4` (Kinsale's IR feed, KNSL) and `ET` (etnet, 0639.HK). Follow-up to SPEC-011 (#89).

### SPEC-011: Dividend Pay Dates from the Issuer
**Status**: ✅ Complete
**Location**: [011-pay-dates/](011-pay-dates/)
**Description**: Add the issuer's own distribution table (iShares UK, source `IS`, configured per instrument in `dividend_sources.txt`) to the dividend files: the real pay date of every distribution, the amount where it differs from Yahoo's, and a distribution the issuer has announced as a `declared` upcoming row. Research in [docs/research/dividend_pay_date_sources.md](../docs/research/dividend_pay_date_sources.md) (#87).

### SPEC-010: The Dividend Calendar
**Status**: ✅ Complete
**Location**: [010-dividends/](010-dividends/)
**Description**: Publish every instrument's past dividends and its next one, declared or projected, beside the prices, with a hand-kept `distributions.txt` for instruments no source covers. Stage DV-F of the Portfolio Tracker dividend design (#85).

### SPEC-009: One-Off Imports for Closed Holdings
**Status**: ✅ Complete
**Location**: [009-closed-holdings/](009-closed-holdings/)
**Description**: Import real price history once for instruments no longer held, from a separate configuration the daily run never reads. Written retrospectively from issue #73.

### SPEC-008: Rename the GF Source Code to YA
**Status**: ✅ Complete
**Location**: [008-source-code-rename/](008-source-code-rename/)
**Description**: Rename the misleading Google Finance source code to YA (Yahoo API), keeping GF as a deprecated alias.

### SPEC-007: Daily Price-Change Summary
**Status**: ✅ Complete
**Location**: [007-daily-summary/](007-daily-summary/)
**Description**: Publish a daily summary of price and FX movements, comparing each instrument with its previous distinct price date.

### SPEC-006: History Backfill and Rebuild
**Status**: ✅ Complete
**Location**: [006-history-backfill/](006-history-backfill/)
**Description**: Rebuild stored history from true-dated source data, deleting scrape-dated and carry-forward rows while protecting rows a flaky source omits.

### SPEC-005: End-of-Day FX Rates
**Status**: ✅ Complete
**Location**: [005-fx-rates/](005-fx-rates/)
**Description**: Snap daily exchange rates as GBP per 1 unit of foreign currency, for NZD, SGD, USD and HKD.

### SPEC-004: Identifier Aliases
**Status**: ✅ Complete
**Location**: [004-identifier-aliases/](004-identifier-aliases/)
**Description**: Fetch a fund once from one source identifier and publish it under several, so a fund can change source without stranding its history.

### SPEC-003: True Price Dates and Currency
**Status**: ✅ Complete
**Location**: [003-price-date-and-currency/](003-price-date-and-currency/)
**Description**: Store the price date reported by each source plus the quoting currency, keyed on (Fund, Date) with upsert semantics.

### SPEC-002: Rolling 90-Day Price History
**Status**: ✅ Complete
**Location**: [002-rolling-price-history/](002-rolling-price-history/)
**Description**: Preserve complete price history while producing a derived CSV for the latest 90 calendar days.

### SPEC-001: Yahoo Finance API Integration
**Status**: ✅ Complete  
**Location**: [001-yahoo-finance-api/](001-yahoo-finance-api/)  
**Description**: Replace Google Finance web scraping with Yahoo Finance API for more reliable stock/fund price data.

## Specification Workflow

All new features follow the Spec-Driven Development (SDD) workflow:

### 1. SPECIFY
Define **what** to build and **why**:
- User needs and problems
- Success criteria
- Scope and constraints

**Output**: `spec.md`

### 2. CLARIFY (Optional)
Resolve ambiguities:
- Edge cases
- Integration points
- Dependencies
- Open questions

**Output**: `clarify.md` or notes in `spec.md`

### 3. PLAN
Define **how** to build it:
- Technical approach
- Architecture changes
- Technology choices
- Constraints and trade-offs

**Output**: `plan.md` (optional for a small spec; `spec.md` then carries the plan)

### 4. TASKS
Break into manageable units:
- Small, discrete tasks
- Each task = one TDD cycle
- Clear acceptance criteria
- Logical sequence

**Output**: `tasks.md` (optional for a small spec)

### 5. IMPLEMENT
Execute with TDD discipline:
- RED: Write failing test
- GREEN: Implement minimal code
- REFACTOR: Improve code
- Review and validate

**Output**: Working code + tests

## Creating New Specifications

### Quick Start

1. **Create spec directory**:
   ```bash
   mkdir -p specs/00X-feature-name
   cd specs/00X-feature-name
   ```

2. **Copy templates** (`plan.md` and `tasks.md` only when the spec is large enough
   to need them):
   ```bash
   cp ../../.specify/templates/spec-template.md spec.md
   cp ../../.specify/templates/plan-template.md plan.md
   cp ../../.specify/templates/tasks-template.md tasks.md
   ```

3. **Fill in templates** following the workflow

4. **Update tracking**:
   - Add to this README
   - Open a GitHub issue for the work and reference it from the spec

### Naming Convention

```
specs/
└── XXX-feature-name/
    ├── spec.md           # SPECIFY phase
    ├── clarify.md        # CLARIFY phase (optional)
    ├── plan.md           # PLAN phase (optional for a small spec)
    ├── tasks.md          # TASKS phase (optional for a small spec)
    └── implementation.md # IMPLEMENT phase notes (optional)
```

**Spec ID Format**: `XXX` = 3-digit number (001, 002, 003, ...)

**Feature Name**: Lowercase with hyphens (e.g., `yahoo-finance-api`, `bloomberg-integration`)

## Specification Status

| Status | Meaning |
|--------|---------|
| ✅ Complete | Fully implemented and tested |
| 🔄 In Progress | Currently being worked on |
| 📋 Planned | Spec created, not started |
| 🤔 Draft | Specification in progress |
| ⏸️ Paused | Work temporarily stopped |
| ❌ Cancelled | Spec abandoned |

## Guidelines

### Spec Quality Standards

1. **Clear User Need**: Every spec must answer "who needs this and why?"
2. **Measurable Success**: Define concrete success criteria
3. **Scoped Appropriately**: Not too big, not too small
4. **Technically Feasible**: Plan must be realistic
5. **Task Breakdown**: Tasks should be 1-4 hours each

### TDD Integration

All implementation follows **mandatory TDD workflow**:
- Each task becomes a RED-GREEN-REFACTOR cycle
- Tests written before code
- Coverage gates hold: 90%+ overall, 95%+ on `scrape_fund_price.py` (both enforced in CI)
- See: `constitution.md` for TDD requirements

### Commit Messages

Reference spec ID in commits:
```
RED: Add test for Bloomberg price scraping (SPEC-002)
GREEN: Implement Bloomberg scraper (SPEC-002)
REFACTOR: Extract common scraping logic (SPEC-002)
```

## Templates

Templates are available in `.specify/templates/`:
- `spec-template.md` - Specification template
- `plan-template.md` - Technical plan template
- `tasks-template.md` - Task breakdown template

## Related Documentation

- [Constitution](../constitution.md) - Project principles and standards
- [Spec Kit Assessment](../docs/archive/spec_kit_assessment.md) - Archived: background on the migration
- [TDD Workflow](../docs/technical_documentation/tdd_workflow.md) - TDD guidelines

## Questions?

See the [archived Spec Kit Assessment](../docs/archive/spec_kit_assessment.md) for background about the Spec Kit approach and how it integrates with our TDD workflow.
