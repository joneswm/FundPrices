"""Run the scraper when a consumer asks for it (SPEC-015).

A loop over two directories. The consumer leaves `request.json` in one; this
program starts the daily run for each new request and publishes the data files
and a report, `status.json`, in the other. The formats, and how to run the
container, are in README.md beside this file.

Standard library only, and no import of the scraper: a run is a process of its
own, so one that crashes, hangs or runs out of memory costs that run alone.
"""

import contextlib
import datetime
import gzip
import io
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
import urllib.request

VERSION = 1
POLL_SECONDS = 30
MAX_RUNS_A_DAY = 6
# A run takes about a minute. The limit leaves time for the download before it,
# so a consumer has its answer within ten minutes of asking.
RUN_SECONDS = 480
KILL_SECONDS = 5
WATCH_SECONDS = 0.5

ARCHIVE_URL = "https://codeload.github.com/joneswm/FundPrices/tar.gz/refs/heads/main"
# Shorter than the grace a container should be given to stop, as a wait on the
# network is the one thing a stop does not cut short.
HTTP_TIMEOUT = 20
FETCH_SECONDS = 60
MAX_DOWNLOAD_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_REQUEST_BYTES = 4096
MAX_STATUS_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024

MAX_LINES = 50
MAX_LINE_LENGTH = 300

SCRAPER = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scrape_fund_price.py"
)

# The daily run's configuration, read from the directory it runs in.
LISTS = (
    "funds.txt",
    "fx_pairs.txt",
    "closed_holdings.txt",
    "distributions.txt",
    "dividend_sources.txt",
)
# What the daily run writes, beside one PRICE_FILE per fund. In the order of
# publishing: a reader that sees a new price or rate file sees the rest new too.
SUMMARY = "daily_summary.md"
PRICE_FILES = (
    "prices_history.csv",
    "prices_history_90_days.csv",
    "latest_prices.csv",
    "fx_history.csv",
    "latest_fx.csv",
)
DATA_FILES = (
    "dividends_history.csv",
    "dividends_upcoming.csv",
    "uk_cpi.csv",
    "uk_bank_rate.csv",
    "daily_summary.csv",
    SUMMARY,
) + PRICE_FILES
PRICE_FILE = re.compile(r"latest_[A-Za-z0-9][A-Za-z0-9.:^=_-]{0,63}\.price")
# Without these two a run would publish a history of a few days as the whole.
REQUIRED = ("funds.txt", os.path.join("data", "prices_history.csv"))

REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
COMMIT_ID = re.compile(r"[0-9a-f]{40}")


class StartError(Exception):
    """There is no usable starting state from this source."""


def log(text):
    print(text, flush=True)


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc)


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def plain(text):
    """One bounded line without control characters, fit to show as it is."""
    kept = "".join(c for c in text if unicodedata.category(c)[0] != "C")
    return kept.strip()[:MAX_LINE_LENGTH]


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def read_regular(path, limit):
    """The bytes of a regular file of at most `limit` bytes.

    A link is not followed and a pipe is not waited on: each is an OSError or
    a ValueError, as a larger file is.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("not a regular file")
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("too large")
    return data


def write_whole(path, data):
    """Write a file under a temporary name in its directory and rename it."""
    directory, name = os.path.split(path)
    temporary = os.path.join(directory, f".{name}.tmp")
    try:
        with open(temporary, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temporary)
        raise


def copy_files(source, target, names):
    """Copy those of `names` that are regular files; the rest are left."""
    os.makedirs(target, exist_ok=True)
    for name in names:
        with contextlib.suppress(FileNotFoundError):
            path = os.path.join(source, name)
            if stat.S_ISREG(os.lstat(path).st_mode):
                data = read_regular(path, MAX_FILE_BYTES)
                write_whole(os.path.join(target, name), data)


def data_names(directory):
    """The expected data files in publishing order, the .price files first."""
    prices = sorted(
        name for name in os.listdir(directory) if PRICE_FILE.fullmatch(name)
    )
    return prices + list(DATA_FILES)


# ---------------------------------------------------------------------------
# The starting state
# ---------------------------------------------------------------------------


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """The archive is served from the address asked; anywhere else is refused."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirects)


def fetch_archive(stop):
    """Download the repository's main branch as a compressed archive."""
    request = urllib.request.Request(ARCHIVE_URL, headers={"User-Agent": "FundPrices"})
    deadline = time.monotonic() + FETCH_SECONDS
    body = bytearray()
    with OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
        while chunk := response.read(64 * 1024):
            body += chunk
            if len(body) > MAX_DOWNLOAD_BYTES:
                raise StartError("the archive is too large")
            if time.monotonic() > deadline:
                raise StartError("the download is too slow")
            if stop.wait():
                raise StartError("stopping")
    return bytes(body)


class Expanding:
    """The archive's expanded bytes, refused past a total."""

    def __init__(self, archive):
        self.file = gzip.GzipFile(fileobj=io.BytesIO(archive))
        self.left = MAX_ARCHIVE_BYTES

    def read(self, size):
        data = self.file.read(size)
        self.left -= len(data)
        if self.left < 0:
            raise StartError("the archive expands too far")
        return data


def wanted_path(member_name):
    """Where an archive member goes, or None for one that is not expected."""
    _, _, path = member_name.partition("/")
    if path in LISTS:
        return path
    folder, _, name = path.partition("/")
    if folder == "data" and (name in DATA_FILES or PRICE_FILE.fullmatch(name)):
        return os.path.join("data", name)
    return None


def unpack(archive, target):
    """Take the expected files out of an untrusted archive.

    Nothing is extracted by the archive's own account of itself: a member is a
    regular file whose name is on the list, and its bytes are written to a new
    file under that name. Links, devices, code and everything else are passed
    over.

    Returns:
        The commit the archive says it is of, or None

    Raises:
        StartError, or whatever a damaged archive raises
    """
    os.mkdir(os.path.join(target, "data"))
    with tarfile.open(fileobj=Expanding(archive), mode="r|") as members:
        for member in members:
            path = wanted_path(member.name)
            if path is None or not member.isreg():
                continue
            if member.size > MAX_FILE_BYTES:
                raise StartError(f"{path} is too large")
            # "x": a second member of one name is an error, not an overwrite.
            with open(os.path.join(target, path), "xb") as file:
                shutil.copyfileobj(members.extractfile(member), file)
        commit = members.pax_headers.get("comment", "")
    require_start(target)
    return commit if COMMIT_ID.fullmatch(commit) else None


def require_start(directory):
    for name in REQUIRED:
        if not os.path.isfile(os.path.join(directory, name)):
            raise StartError(f"no {name}")


# ---------------------------------------------------------------------------
# One run of the scraper
# ---------------------------------------------------------------------------


class Stop:
    """A request to end, safe to make from a signal handler and to wait on."""

    def __init__(self):
        self._reader, self._writer = os.pipe()

    def set(self, *_):
        os.write(self._writer, b"x")

    def wait(self, seconds=0):
        """Wait up to `seconds`; True once a stop has been asked for."""
        return bool(select.select([self._reader], [], [], seconds)[0])

    def __del__(self):
        os.close(self._reader)
        os.close(self._writer)


def end(process):
    """Stop the scraper and whatever it started."""
    for number in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, number)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(KILL_SECONDS)


def run_scraper(directory, scratch, stop):
    """Run the daily scrape in `directory`, on its lists and its data/.

    Returns:
        (exit code, output), the code as a shell gives it: 124 for a run over
        the time limit, 128 and the number for one ended by a signal. None
        when a stop was asked for.
    """
    # Isolated (-I): the working directory holds downloaded files, and nothing
    # in it can stand in for a module.
    command = [sys.executable, "-I", "-B", SCRAPER, "--no-browser"]
    environment = {
        **os.environ,
        "HOME": scratch,
        "XDG_CACHE_HOME": os.path.join(scratch, "cache"),
        "OPENBLAS_NUM_THREADS": "1",
    }
    with tempfile.TemporaryFile(dir=scratch) as output:
        process = subprocess.Popen(
            [*command, "--data-dir", "data"],
            cwd=directory,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=output,
            start_new_session=True,
        )
        deadline = time.monotonic() + RUN_SECONDS
        code = None
        while process.poll() is None:
            if stop.wait(WATCH_SECONDS):
                end(process)
                return None
            if time.monotonic() > deadline:
                end(process)
                code = 124
        if code is None:
            code = process.returncode
        output.seek(0)
        text = output.read(MAX_OUTPUT_BYTES).decode(errors="replace")
    return (code if code >= 0 else 128 - code), text


def printed_failures(output):
    """The failures the scraper printed at its end."""
    prefix = "Error: "
    return [
        line[len(prefix) :] for line in output.splitlines() if line.startswith(prefix)
    ]


def attention_lines(summary):
    """The lines under Attention in a daily summary, without their Markdown."""
    _, _, rest = summary.partition("\n## Attention\n")
    section, _, _ = rest.partition("\n## ")
    return [
        line[2:].replace("**", "")
        for line in section.splitlines()
        if line.startswith("- ")
    ]


# ---------------------------------------------------------------------------
# Requests and the report
# ---------------------------------------------------------------------------


def read_request(path):
    """The id of the request waiting at `path`, or None when there is none.

    Raises:
        OSError, ValueError: a file that is not a version 1 request
    """
    try:
        text = read_regular(path, MAX_REQUEST_BYTES)
    except FileNotFoundError:
        return None
    request = parse_version_1(text)
    request_id = request.get("id")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        raise ValueError("no usable id")
    return request_id


def parse_version_1(data):
    try:
        parsed = json.loads(data)
    except RecursionError:
        raise ValueError("nested too deep") from None
    if not isinstance(parsed, dict):
        raise ValueError("not an object")
    version = parsed.get("version")
    if type(version) is not int or version != VERSION:
        raise ValueError("not a version this program knows")
    return parsed


def new_status():
    return {
        "version": VERSION,
        "updated_at": None,
        "running": None,
        "last_request": None,
        "last_run": None,
        "runs": [],
    }


def read_status(path):
    """The report an earlier start left, or a new one."""
    try:
        stored = parse_version_1(read_regular(path, MAX_STATUS_BYTES))
        status = {name: stored[name] for name in new_status()}
        if not all(isinstance(start, str) for start in status["runs"]):
            raise ValueError("runs are not times")
        for name in ("last_request", "last_run"):
            if not isinstance(status[name], (dict, type(None))):
                raise ValueError(f"{name} is not an object")
        return status
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError) as error:
        log(f"status.json is not usable, starting a new one: {plain(repr(error))}")
    return new_status()


class Sidecar:
    """The loop, and the report it keeps in `status.json`."""

    def __init__(self, data_dir, requests_dir, stop, clock=utc_now):
        self.data_dir = data_dir
        self.request_path = os.path.join(requests_dir, "request.json")
        self.status_path = os.path.join(data_dir, "status.json")
        self.stop = stop
        self.clock = clock
        self.refused = None
        self.unsaved = False
        for directory in (data_dir, os.path.join(data_dir, "lists")):
            self.remove_leftovers(directory)
        self.status = read_status(self.status_path)
        if self.status["running"] is not None:
            self.status["running"] = None
            self.save()

    @staticmethod
    def remove_leftovers(directory):
        """Remove the temporary files of a write that was cut off."""
        if os.path.isdir(directory):
            for name in os.listdir(directory):
                if name.startswith(".") and name.endswith(".tmp"):
                    os.remove(os.path.join(directory, name))

    def save(self):
        self.unsaved = True
        self.status["updated_at"] = stamp(self.clock())
        text = json.dumps(self.status, indent=2) + "\n"
        write_whole(self.status_path, text.encode())
        self.unsaved = False

    def run(self):
        """Look for a request every POLL_SECONDS until told to stop."""
        while True:
            try:
                self.look()
            except OSError as error:
                log(f"Trying again: {plain(str(error))}")
            if self.stop.wait(POLL_SECONDS):
                return

    def look(self):
        """Answer the waiting request, if it has not been answered."""
        if self.unsaved:
            self.save()
        try:
            request_id = read_request(self.request_path)
            self.refused = None
        except (OSError, ValueError) as error:
            reason = plain(str(error))
            if reason != self.refused:
                log(f"request.json refused: {reason}")
            self.refused = reason
            return
        answered = (self.status["last_request"] or {}).get("id")
        if request_id is None or request_id == answered:
            return

        outcome = self.answer(request_id)
        self.status["running"] = None
        if outcome is not None:
            log(f"Request {request_id}: {outcome}")
            self.status["last_request"] = {
                "id": request_id,
                "outcome": outcome,
                "answered_at": stamp(self.clock()),
            }
        self.save()

    def answer(self, request_id):
        """Make a run for a request. None when a stop cut it short."""
        began = stamp(self.clock())
        today = [start for start in self.status["runs"] if start[:10] == began[:10]]
        self.status["runs"] = today
        if len(today) >= MAX_RUNS_A_DAY:
            return "cap_reached"

        self.status["running"] = request_id
        self.save()
        with tempfile.TemporaryDirectory(prefix="run-") as scratch:
            try:
                directory, commit, notes = self.prepare(scratch)
            except StartError as error:
                log(f"No run could start: {plain(str(error))}")
                return None if self.stop.wait() else "failed"
            if self.stop.wait():
                return None

            # Counted before it starts, so a run that takes the container down
            # with it is counted too.
            today.append(began)
            self.save()
            result = run_scraper(directory, scratch, self.stop)
            if result is None:
                return None
            self.status["last_run"] = {
                "request_id": request_id,
                "started_at": began,
                **self.finish(directory, *result, notes),
                "started_from": commit,
            }
        return "ran"

    def prepare(self, scratch):
        """Lay out a run's directory: the repository's files, or the last ones.

        Returns:
            (directory, commit or None, notes for the report)
        """
        try:
            directory = os.path.join(scratch, "repository")
            os.mkdir(directory)
            commit = unpack(fetch_archive(self.stop), directory)
            notes = []
        # Any error at all: what a hostile archive can raise is not a list to
        # keep, and each means the same.
        except Exception as error:
            reason = plain(str(error) or repr(error))
            log(f"Not starting from the repository: {reason}")
            directory = os.path.join(scratch, "published")
            commit = None
            notes = [f"Started from the last published files: {reason}"]
            self.copy_published(directory)
        # Not read by a run, which writes it last: one that is there afterwards
        # is this run's, and says it reached its end.
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(directory, "data", SUMMARY))
        return directory, commit, notes

    def copy_published(self, directory):
        try:
            data = os.path.join(directory, "data")
            copy_files(os.path.join(self.data_dir, "lists"), directory, LISTS)
            copy_files(self.data_dir, data, data_names(self.data_dir))
        except (OSError, ValueError) as error:
            raise StartError(f"the last published files: {error}") from error
        require_start(directory)

    def finish(self, directory, code, output, notes):
        """Publish what a finished run wrote; the run's part of the report."""
        failures = printed_failures(output)
        data = os.path.join(directory, "data")
        published = False
        attention = []
        try:
            summary = read_regular(os.path.join(data, SUMMARY), MAX_FILE_BYTES)
            attention = attention_lines(summary.decode(errors="replace"))
        except (OSError, ValueError):
            summary = None
        if code == 124:
            failures.insert(0, f"run: stopped at the time limit, {RUN_SECONDS} seconds")
        # The scraper exits 1 with its failures printed; a traceback exits 1 too.
        elif summary is None or not (code == 0 or (code == 1 and failures)):
            failures.insert(0, f"run: did not finish (exit code {code}); see the log")
            code = code or 1
        else:
            try:
                lists = os.path.join(self.data_dir, "lists")
                copy_files(directory, lists, LISTS)
                copy_files(data, self.data_dir, data_names(data))
                published = True
            except (OSError, ValueError) as error:
                failures.insert(0, f"publish: {error}")
                code = 1
        for failure in failures:
            log(f"Error: {plain(failure)}")
        return {
            "finished_at": stamp(self.clock()),
            "exit_code": code,
            "published": published,
            "failures": [plain(line) for line in failures[:MAX_LINES]],
            "attention": [plain(line) for line in (notes + attention)[:MAX_LINES]],
        }


def main():
    data_dir = os.environ.get("SIDECAR_DATA_DIR", "/fundprices")
    requests_dir = os.environ.get("SIDECAR_REQUESTS_DIR", "/fundprices-requests")
    for directory, access in ((data_dir, os.W_OK), (requests_dir, os.R_OK)):
        if not os.path.isdir(directory) or not os.access(directory, access | os.X_OK):
            raise SystemExit(f"{directory} is missing or not accessible to this user")

    # The consumer reads the files as another user.
    os.umask(0o022)
    stop = Stop()
    signal.signal(signal.SIGTERM, stop.set)
    signal.signal(signal.SIGINT, stop.set)
    watcher = Sidecar(data_dir, requests_dir, stop)
    log(f"Publishing in {data_dir}, waiting for requests in {requests_dir}")
    watcher.run()
    log("Stopped")


if __name__ == "__main__":
    main()
