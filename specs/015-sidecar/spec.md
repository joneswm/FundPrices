# SPEC-015: Running the Scraper Beside a Consumer

**Status**: ✅ Complete
**Created**: 2026-12-26
**Type**: Feature (two run options, a container image)

> GitHub starts scheduled runs hours late, and a fund publishes a day's price only the next
> morning. A consumer that wants the day's closes at a time it chooses can run the scraper
> itself. This spec makes that possible without changing what the repository's own daily run
> does: that run stays the history of record.

---

## User Need

**As** a program that consumes FundPrices' files
**I want** to ask for a run at a time of my choosing and read the result from a directory
**So that** I need neither GitHub's schedule nor a GitHub token

## Proposed Solution

1. Two options for the daily run. `--no-browser` turns off its one use of a browser, the FT
   summary-page fallback, and Playwright need not be installed. `--data-dir DIR` keeps the
   whole run in another directory.
2. `sidecar/`: a container image holding the scraper, without Playwright, and a
   standard-library loop that answers requests left in one directory and publishes the files
   and a report in another. It listens on no port and holds no secret. How to run it and the
   format of the two files are [`sidecar/README.md`](../../sidecar/README.md).

## Success Criteria

### The options

- **FR1**: Without the options the daily run writes the same bytes as before
- **FR2**: Playwright is imported only when the fallback starts a browser
- **FR3**: With `--no-browser` an FT fund whose dated endpoint fails is a failure like any other:
  the endpoint's error is reported and the stored price is carried
- **FR4**: With `--data-dir` every step reads and writes that directory, and `data/` is not touched
- **FR5**: Either option with a mode other than the daily run is an error (exit 2), and so is an
  empty directory name
- **FR6**: Every output file is written under a temporary name and renamed, so a reader sees the
  old file or the new one. A write that fails leaves the old file

### The sidecar

- **FR7**: `request.json` is looked at every 30 seconds. A request whose id has not been answered
  starts a run; one run at a time; a request that arrives during a run is answered after it
- **FR8**: A run starts from the files on this repository's `main`, read from the public archive.
  When that cannot be had it starts from the last published files; with none, the request is
  answered `failed`
- **FR9**: The archive is untrusted. Only regular files with expected names are taken from it,
  under ceilings on the download, on each file and on the whole. Its code is never used: the
  scraper that runs is the image's
- **FR10**: At most six runs in a UTC day, counted in `status.json` so that a restart does not
  reset it. A further request is answered `cap_reached`
- **FR11**: A run that finished is published, failures or not, as the scrape workflow commits
  it: each file by rename, the price and FX files last. A run that crashed or passed the time
  limit publishes nothing
- **FR12**: `status.json` says what the last request got and how the last run went. Text in it is
  bounded and holds no control character
- **FR13**: SIGTERM stops the scraper and the loop. The request it interrupted is not answered, so
  the next start runs it again
- **FR14**: The image's dependencies are locked by hash and exclude Playwright. It runs as a fixed
  non-root user, with a read-only root and one small writable temporary directory

## Decisions

- **The rename applies to every run**, not only with `--data-dir`: one way to write a file, and
  the bytes are the same
- **The instrument lists come from the archive too** (`funds.txt` and the others), so an
  instrument added here is fetched without a new image. They are published in `lists/` beside
  the data files, for the start from the last published files
- **How a finished run is told from a crashed one**: the summary is the last file a run writes. The
  sidecar removes the starting copy and requires a new one, with exit code 0, or 1 with the
  failures printed
- **The time limit is eight minutes.** A run takes about a minute, and every request is then
  answered within ten

## Out of Scope

- Pushing the sidecar's files anywhere
- Publishing the image
