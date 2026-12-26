# The Scraper Beside a Consumer

A container that runs FundPrices' daily scrape when a consumer asks for it and publishes the
files in a directory the consumer reads (SPEC-015). It publishes nothing to this repository,
whose own daily run stays the history of record: every run starts from that record.

## Running it

```bash
docker build -f sidecar/Dockerfile -t fundprices-sidecar .     # from the repository's root

docker run -d --name fundprices \
  --read-only --tmpfs /tmp:size=64m,mode=1777,noexec,nosuid,nodev \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --memory 384m --memory-swap 384m --pids-limit 128 \
  --stop-timeout 30 --restart unless-stopped \
  -v fundprices-data:/fundprices \
  -v fundprices-requests:/fundprices-requests:ro \
  fundprices-sidecar
```

| What | Value |
|---|---|
| User | 10001:10001, fixed in the image |
| `/fundprices` | Written. The data files, `status.json` and `lists/`. A new named volume takes the right owner by itself; a bind mount must be writable by 10001 |
| `/fundprices-requests` | Only read. Holds `request.json`, which user 10001 must be able to read. The consumer writes here, so the directory must be made the consumer's; a new named volume is root's |
| `/tmp` | Written, and empty after each run. A run needs a few megabytes |
| Network | Outbound HTTPS, to the price sources and `codeload.github.com`. It listens on no port |
| Environment | None needed. `SIDECAR_DATA_DIR` and `SIDECAR_REQUESTS_DIR` name other directories |
| Stopping | SIGTERM; exit code 0. Allow 30 seconds: a stop waits for a network read |

A directory that is missing or closed to the user ends the program with an error. The
scraper's warnings and the outcome of each request are in the container's log.

## What it does with a request

It looks at `request.json` every 30 seconds. A request whose `id` is not the last one answered
is answered, one at a time; only the newest is ever in the file.

1. **Start from the record.** The archive of this repository's `main` is downloaded and its data
   files and instrument lists taken out, by name, as regular files, under size limits. Its code
   is not used. If that fails, the run starts from the last published files.
2. **Scrape**: `scrape_fund_price.py --no-browser --data-dir data`, the copy in the image, for
   at most eight minutes.
3. **Publish** each file by rename, the price and FX files last. A run with failures is published,
   as the scrape workflow commits one. A run that crashed or was stopped publishes nothing.
4. **Report** in `status.json`.

At most six runs a UTC day. A request interrupted by a stop is run again at the next start.

## The two files

Version 1. A file with another `version` is refused. Times are UTC, `YYYY-MM-DDTHH:MM:SSZ`.
Write `request.json` under another name and rename it.

```json
{"version": 1, "id": "7f0c0f0e-3c0b-4f0e-9a51-3d0f5b0f7a11", "at": "2026-12-27T09:30:00Z", "reason": "schedule"}
```

`id` is new for each request: 1 to 64 letters, digits and hyphens. `at` and `reason` (`schedule` or
`admin`) are for a reader; nothing is decided by them. The file is at most 4 KB.

```json
{
  "version": 1,
  "updated_at": "2026-12-27T09:31:12Z",
  "running": null,
  "last_request": {"id": "7f0c...", "outcome": "ran", "answered_at": "2026-12-27T09:31:12Z"},
  "last_run": {
    "request_id": "7f0c...", "started_at": "2026-12-27T09:30:02Z", "finished_at": "2026-12-27T09:31:12Z",
    "exit_code": 0, "published": true, "started_from": "<commit of this repository, or null>",
    "failures": [], "attention": []
  },
  "runs": ["2026-12-27T09:30:02Z"]
}
```

| Field | Meaning |
|---|---|
| `updated_at` | When the file was last written. Nothing is written while idle |
| `running` | The id of the request being answered, else null |
| `last_request` | Null before the first answer. `outcome`: `ran`, a run was made, whatever its exit code; `cap_reached`, the day's six are used; `failed`, there was nothing to start from |
| `last_run` | Null before the first run. A request that made no run leaves it as it was |
| `exit_code` | 0, every value was obtained. 1, some were not, or nothing could be published (`published` is false). 124, stopped at the time limit. 128 and a signal's number, ended by it; 137 is usually memory |
| `started_from` | Null when the run started from the last published files; the first `attention` line then says why |
| `failures`, `attention` | At most 50 lines of 300 characters, without control characters. Some of the text comes from the sources: show it as plain text |
| `runs` | The start of each run of the current UTC day, which the limit counts. A run is listed before it starts |

## Updating the image

The image holds the scraper as it was when built; an instrument added to `funds.txt` needs no
new image, a change to the scraper does.

- **Base image**: replace the digest in `Dockerfile` with the one
  `docker buildx imagetools inspect python:3.12-slim` prints.
- **Packages**: write the lock again from the repository's root, with
  [uv](https://docs.astral.sh/uv/), keeping its first two comment lines. It takes the floors of
  `requirements.txt` without Playwright and coverage:

  ```bash
  grep -vE '^(#|playwright|coverage)' requirements.txt |
    uv pip compile - --python-version 3.12 --python-platform x86_64-manylinux_2_28 \
      --generate-hashes --only-binary :all: --no-header --no-annotate
  ```

`./run_tests.sh unit` runs `sidecar/test_sidecar.py` with the rest.
