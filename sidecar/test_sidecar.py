import contextlib
import datetime
import gzip
import io
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

import sidecar

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
COMMIT = "0123456789abcdef0123456789abcdef01234567"
FIRST = "7f0c0f0e-3c0b-4f0e-9a51-3d0f5b0f7a11"
SECOND = "7f0c0f0e-3c0b-4f0e-9a51-3d0f5b0f7a22"
NOON = datetime.datetime(2026, 12, 27, 12, 0, tzinfo=datetime.timezone.utc)

# What the stand-in scraper does unless a test says otherwise: adds a price to
# the history it was started with and writes the summary last.
GOOD_RUN = """
with open("data/prices_history.csv", "a") as f:
    f.write("QQQ,2026-12-24,707.00,USD\\n")
with open("data/daily_summary.md", "w") as f:
    f.write("# Summary\\n\\n## Attention\\n\\nNone\\n\\n## Biggest movers\\n")
"""


def archive_of(files, commit=COMMIT, extra=()):
    """A repository archive as GitHub serves one: `{path: text}` under one top."""
    raw = io.BytesIO()
    headers = {"comment": commit} if commit else {}
    with tarfile.open(
        fileobj=raw, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers=headers
    ) as archive:
        for path, text in files.items():
            member = tarfile.TarInfo(f"FundPrices-main/{path}")
            member.size = len(text.encode())
            archive.addfile(member, io.BytesIO(text.encode()))
        for member in extra:
            archive.addfile(member)
    return raw.getvalue()


REPOSITORY = {
    "funds.txt": "YA,QQQ\n",
    "fx_pairs.txt": "USDGBP\n",
    "scrape_fund_price.py": "raise SystemExit('the archive was run')\n",
    "data/prices_history.csv": "Fund,Date,Price,Currency\nQQQ,2026-12-23,700,USD\n",
    "data/latest_QQQ.price": "700\n",
    "data/daily_summary.md": "# Yesterday\n\n## Attention\n\n- **OLD**: old\n",
}


class SidecarCase(unittest.TestCase):
    """A sidecar over scratch directories, with the archive and scraper faked."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = os.path.join(scratch.name, "data")
        self.requests = os.path.join(scratch.name, "requests")
        self.temporary = os.path.join(scratch.name, "tmp")
        for directory in (self.data, self.requests, self.temporary):
            os.mkdir(directory)
        self.scraper = os.path.join(scratch.name, "scraper.py")
        self.scrapes(GOOD_RUN)
        self.archive = archive_of(REPOSITORY)
        self.now = NOON
        self.logged = []
        self.enterContext(patch.object(sidecar, "log", self.logged.append))
        self.enterContext(patch.object(tempfile, "tempdir", self.temporary))
        self.enterContext(patch.object(sidecar, "SCRAPER", self.scraper))
        self.enterContext(patch.object(sidecar, "WATCH_SECONDS", 0.01))
        self.enterContext(patch.object(sidecar, "fetch_archive", self.fetch))

    if not hasattr(unittest.TestCase, "enterContext"):  # Python 3.10

        def enterContext(self, manager):
            value = manager.__enter__()
            self.addCleanup(manager.__exit__, None, None, None)
            return value

    def fetch(self, stop):
        if isinstance(self.archive, Exception):
            raise self.archive
        return self.archive

    def scrapes(self, code):
        with open(self.scraper, "w") as f:
            f.write(code)

    def ask(self, request_id=FIRST, **fields):
        request = {
            "version": 1,
            "id": request_id,
            "at": "2026-12-27T12:00:00Z",
            "reason": "schedule",
        }
        self.write(self.requests, "request.json", json.dumps({**request, **fields}))

    def write(self, directory, name, text):
        path = os.path.join(directory, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
        return path

    def published(self, name):
        with open(os.path.join(self.data, name)) as f:
            return f.read()

    def status(self):
        return json.loads(self.published("status.json"))

    def sidecar(self):
        return sidecar.Sidecar(
            self.data, self.requests, sidecar.Stop(), clock=lambda: self.now
        )

    def answer(self, **fields):
        """Ask, look once, and return the status."""
        self.ask(**fields)
        self.sidecar().look()
        return self.status()


class TestOneRun(SidecarCase):
    """Test a request is answered with a run and its report."""

    def test_the_status_is_the_documented_one(self):
        """Test every field of status.json after a good run."""
        stamp = "2026-12-27T12:00:00Z"
        self.assertEqual(
            self.answer(),
            {
                "version": 1,
                "updated_at": stamp,
                "running": None,
                "last_request": {"id": FIRST, "outcome": "ran", "answered_at": stamp},
                "last_run": {
                    "request_id": FIRST,
                    "started_at": stamp,
                    "finished_at": stamp,
                    "exit_code": 0,
                    "published": True,
                    "started_from": COMMIT,
                    "failures": [],
                    "attention": [],
                },
                "runs": [stamp],
            },
        )

    def test_the_run_starts_from_the_record_and_is_published(self):
        """Test the history is the archive's plus the run's, with the lists."""
        self.answer()
        self.assertEqual(
            self.published("prices_history.csv").splitlines()[1:],
            ["QQQ,2026-12-23,700,USD", "QQQ,2026-12-24,707.00,USD"],
        )
        self.assertEqual(self.published("latest_QQQ.price"), "700\n")
        self.assertEqual(self.published("lists/funds.txt"), "YA,QQQ\n")
        self.assertFalse(os.path.exists(os.path.join(self.data, "scraper.py")))
        self.assertEqual(os.listdir(self.temporary), [])

    def test_the_scraper_is_the_images_and_is_given_the_options(self):
        """Test the command, and that nothing of the environment's Python leaks in."""
        self.scrapes(
            "import sys, os\n"
            "print('Error: args', *sys.argv[1:], sys.flags.isolated)\n"
            "print('Error: home', os.environ['HOME'] == os.path.dirname(os.getcwd()))\n"
            + GOOD_RUN
            + "raise SystemExit(1)\n"
        )
        self.assertEqual(
            self.answer()["last_run"]["failures"],
            ["args --no-browser --data-dir data 1", "home True"],
        )

    def test_a_scrape_with_failures_is_published_and_reported(self):
        """Test exit 1 after the summary: what the scrape workflow would commit."""
        self.scrapes(
            GOOD_RUN.replace("None", "- **QQQ**: no price obtained this run")
            + "print('Error: QQQ: Yahoo\\x1b[31m down')\nraise SystemExit(1)\n"
        )
        run = self.answer()["last_run"]
        self.assertEqual((run["exit_code"], run["published"]), (1, True))
        self.assertEqual(run["failures"], ["QQQ: Yahoo[31m down"])
        self.assertEqual(run["attention"], ["QQQ: no price obtained this run"])

    def test_the_report_is_bounded(self):
        """Test fifty lines of three hundred characters at most."""
        self.scrapes(
            GOOD_RUN
            + "for i in range(99): print('Error: ' + 'x' * 999)\nraise SystemExit(1)"
        )
        failures = self.answer()["last_run"]["failures"]
        self.assertEqual({len(line) for line in failures}, {300})
        self.assertEqual(len(failures), 50)

    def test_a_crashed_run_publishes_nothing(self):
        """Test a traceback, a signal and a silent early exit are not results."""
        crashes = {
            "import os; os._exit(1)": 1,
            "import os; os.kill(os.getpid(), 9)": 137,
            "raise SystemExit(0)": 1,
        }
        for number, (code, expected) in enumerate(crashes.items()):
            with self.subTest(code):
                self.scrapes("open('data/prices_history.csv', 'w').close()\n" + code)
                status = self.answer(request_id=f"crash-{number}")
                run = status["last_run"]
                self.assertEqual(status["last_request"]["outcome"], "ran")
                self.assertEqual(
                    (run["exit_code"], run["published"]), (expected, False)
                )
                self.assertIn("did not finish", run["failures"][0])
                self.assertEqual(os.listdir(self.data), ["status.json"])

    def test_a_crash_after_the_summary_is_still_a_crash(self):
        """Test exit 1 with no failure printed is a traceback, not a red run."""
        self.scrapes(GOOD_RUN + "import os; os._exit(1)")
        self.assertIs(self.answer()["last_run"]["published"], False)

    def test_a_run_past_the_limit_is_stopped(self):
        """Test the limit, for a scraper that ignores the polite signal too."""
        self.scrapes(
            "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            + GOOD_RUN
            + "time.sleep(60)"
        )
        with patch.multiple(sidecar, RUN_SECONDS=0.5, KILL_SECONDS=0.1):
            run = self.answer()["last_run"]
        self.assertEqual((run["exit_code"], run["published"]), (124, False))
        self.assertIn("time limit", run["failures"][0])

    def test_a_publish_that_fails_is_a_failed_run(self):
        """Test a full disk does not read as a good run."""
        real = sidecar.write_whole

        def write(path, data):
            if path.endswith("latest_prices.csv") or path.endswith("history.csv"):
                raise OSError(28, "No space left on device")
            real(path, data)

        with patch.object(sidecar, "write_whole", write):
            run = self.answer()["last_run"]
        self.assertEqual((run["exit_code"], run["published"]), (1, False))
        self.assertIn("No space left", run["failures"][0])


class TestPublishing(SidecarCase):
    """Test how the files reach the consumer."""

    def test_prices_and_rates_go_last_and_the_status_after_them(self):
        """Test a reader that sees a new price file sees the rest new too."""
        files = {f"data/{name}": f"{name}\n" for name in sidecar.DATA_FILES}
        self.archive = archive_of({**REPOSITORY, **files})
        order = []
        real = os.replace

        def replace(source, target):
            self.assertEqual(os.path.dirname(source), os.path.dirname(target))
            order.append(os.path.basename(target))
            real(source, target)

        with patch.object(os, "replace", replace):
            self.answer()
        self.assertEqual(order[-1], "status.json")
        self.assertEqual(order[-6:-1], list(sidecar.PRICE_FILES))
        self.assertIn("latest_QQQ.price", order[:-6])

    def test_the_file_names_are_the_ones_the_repository_publishes(self):
        """Test a file added to data/ or a new list is not forgotten here."""
        tracked = subprocess.run(
            ["git", "ls-files", "data", "*.txt"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        data = {os.path.basename(p) for p in tracked if p.startswith("data/")}
        lists = {p for p in tracked if "/" not in p} - {"requirements.txt"}
        prices = {name for name in data if sidecar.PRICE_FILE.fullmatch(name)}
        self.assertEqual(data - prices, set(sidecar.DATA_FILES))
        self.assertEqual(lists, set(sidecar.LISTS))

    def test_only_expected_regular_files_are_published(self):
        """Test what else a run leaves in its directory stays there."""
        self.scrapes(
            "import os\nopen('data/odd.csv', 'w').close()\n"
            "os.symlink('/etc/hostname', 'data/latest_fx.csv')\n" + GOOD_RUN
        )
        self.assertIs(self.answer()["last_run"]["published"], True)
        names = os.listdir(self.data)
        self.assertNotIn("odd.csv", names)
        self.assertNotIn("latest_fx.csv", names)

    def test_a_write_that_fails_leaves_the_old_file(self):
        """Test the temporary file does not outlive the error."""
        path = self.write(self.data, "uk_cpi.csv", "old")
        with patch.object(os, "fsync", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                sidecar.write_whole(path, b"new")
        self.assertEqual(self.published("uk_cpi.csv"), "old")
        self.assertEqual(os.listdir(self.data), ["uk_cpi.csv"])

    def test_leftovers_of_an_interrupted_write_are_removed(self):
        """Test a start clears the temporary names, and only those."""
        self.write(self.data, ".prices_history.csv.tmp", "half")
        self.write(self.data, "uk_cpi.csv", "Month\n")
        self.sidecar()
        self.assertEqual(os.listdir(self.data), ["uk_cpi.csv"])


class TestStartingState(SidecarCase):
    """Test where a run starts from, and what is taken from the archive."""

    def test_the_last_published_files_stand_in_for_github(self):
        """Test the fallback keeps the history and the lists, and says so."""
        self.answer()
        self.archive = urllib.error.URLError("no route")
        run = self.answer(request_id=SECOND)["last_run"]
        self.assertEqual((run["exit_code"], run["published"]), (0, True))
        self.assertIsNone(run["started_from"])
        self.assertIn("no route", run["attention"][0])
        self.assertEqual(self.published("prices_history.csv").count("707.00"), 2)

    def test_with_nothing_to_start_from_the_request_fails(self):
        """Test no scrape is made and none is counted."""
        self.archive = urllib.error.URLError("no route")
        status = self.answer()
        self.assertEqual(status["last_request"]["outcome"], "failed")
        self.assertIsNone(status["last_run"])
        self.assertEqual(status["runs"], [])
        self.assertIsNone(status["running"])

    def test_published_files_it_cannot_read_are_no_start(self):
        """Test a file over the ceiling fails the request, not the loop."""
        self.answer()
        self.archive = urllib.error.URLError("no route")
        with patch.object(sidecar, "MAX_FILE_BYTES", 10):
            status = self.answer(request_id=SECOND)
        self.assertEqual(status["last_request"]["outcome"], "failed")
        self.assertIn("too large", self.logged[-2])

    def unpack(self, archive):
        target = tempfile.mkdtemp()
        commit = sidecar.unpack(archive, target)
        found = []
        for directory, _, names in os.walk(target):
            found += [
                os.path.relpath(os.path.join(directory, name), target) for name in names
            ]
        return commit, sorted(found)

    def test_only_the_expected_names_are_taken(self):
        """Test code, other directories, escapes and nested names are left."""
        files = {
            "../../funds.txt": "x",
            "data/../funds.txt": "x",
            "data/sub/latest_fx.csv": "x",
            "data/latest_../x.price": "x",
            "data/evil.csv": "x",
            "sidecar/sidecar.py": "x",
        }
        commit, found = self.unpack(archive_of({**REPOSITORY, **files}))
        self.assertEqual(commit, COMMIT)
        self.assertEqual(
            found,
            [
                "data/daily_summary.md",
                "data/latest_QQQ.price",
                "data/prices_history.csv",
                "funds.txt",
                "fx_pairs.txt",
            ],
        )

    def test_a_link_under_an_expected_name_is_not_taken(self):
        """Test symbolic and hard links and devices are left."""
        extra = []
        for kind, name in (
            (tarfile.SYMTYPE, "data/fx_history.csv"),
            (tarfile.LNKTYPE, "data/latest_fx.csv"),
            (tarfile.FIFOTYPE, "data/uk_cpi.csv"),
        ):
            member = tarfile.TarInfo(f"FundPrices-main/{name}")
            member.type = kind
            member.linkname = "/etc/passwd"
            extra.append(member)
        _, found = self.unpack(archive_of(REPOSITORY, extra=extra))
        self.assertNotIn("data/fx_history.csv", found)
        self.assertNotIn("data/latest_fx.csv", found)
        self.assertNotIn("data/uk_cpi.csv", found)

    def test_an_archive_over_a_ceiling_is_refused(self):
        """Test one file too large, and a small archive that expands too far."""
        with patch.object(sidecar, "MAX_FILE_BYTES", 10):
            with self.assertRaisesRegex(sidecar.StartError, "too large"):
                self.unpack(archive_of(REPOSITORY))
        bomb = archive_of({**REPOSITORY, "docs/zeros": "0" * 500_000})
        self.assertLess(len(bomb), 5000)
        with patch.object(sidecar, "MAX_ARCHIVE_BYTES", 100_000):
            with self.assertRaisesRegex(sidecar.StartError, "expands"):
                self.unpack(bomb)

    def test_a_damaged_or_foreign_archive_falls_back(self):
        """Test each ends as no start, not as an exception out of the loop."""
        partial = {"funds.txt": "YA,QQQ\n"}
        twice = tarfile.TarInfo("FundPrices-main/funds.txt")
        cases = {
            "not gzip": b"<html>",
            "cut short": self.archive[:-40],
            "not a tar": gzip.compress(b"hello"),
            "no history": archive_of(partial),
            "a name twice": archive_of(REPOSITORY, extra=[twice]),
        }
        for number, (name, archive) in enumerate(cases.items()):
            with self.subTest(name):
                self.archive = archive
                status = self.answer(request_id=f"case-{number}")
                self.assertEqual(status["last_request"]["outcome"], "failed")

    def test_an_archive_that_names_no_commit_gives_none(self):
        """Test the commit is a commit id or null, never other text."""
        for commit in ("", "x" * 40):
            with self.subTest(commit):
                self.assertIsNone(self.unpack(archive_of(REPOSITORY, commit))[0])


class TestFetch(unittest.TestCase):
    """Test the download's limits, with the opener faked."""

    def fetch(self, body, stop=None):
        with patch.object(sidecar.OPENER, "open") as opened:
            opened.return_value.__enter__.return_value = body
            result = sidecar.fetch_archive(stop or sidecar.Stop())
        self.url = opened.call_args.args[0].full_url
        return result

    def test_the_public_archive_is_read_whole(self):
        """Test the address and the bytes."""
        self.assertEqual(self.fetch(io.BytesIO(b"x" * 200_000)), b"x" * 200_000)
        self.assertEqual(
            self.url,
            "https://codeload.github.com/joneswm/FundPrices/tar.gz/refs/heads/main",
        )

    def test_a_download_over_the_ceiling_is_refused(self):
        """Test the size is counted as it arrives, not read from a header."""
        with patch.object(sidecar, "MAX_DOWNLOAD_BYTES", 1000):
            with self.assertRaisesRegex(sidecar.StartError, "too large"):
                self.fetch(io.BytesIO(b"x" * 2000))

    def test_a_slow_download_is_given_up(self):
        """Test the limit is on the whole, as a drip never trips a timeout."""
        with patch.object(sidecar, "FETCH_SECONDS", -1):
            with self.assertRaisesRegex(sidecar.StartError, "too slow"):
                self.fetch(io.BytesIO(b"x"))

    def test_a_stop_ends_the_download(self):
        """Test the wait for a shutdown is one chunk at most."""
        stop = sidecar.Stop()
        stop.set()
        with self.assertRaisesRegex(sidecar.StartError, "stopping"):
            self.fetch(io.BytesIO(b"x"), stop)

    def test_a_redirect_is_not_followed(self):
        """Test the archive comes from the address asked or not at all."""
        handler = sidecar.NoRedirects()
        self.assertIsNone(
            handler.redirect_request(None, None, 302, "", {}, "http://other/")
        )


class TestRequests(SidecarCase):
    """Test which requests start a run."""

    def test_an_answered_request_is_not_run_again(self):
        """Test the same file, looked at again and after a restart."""
        first = self.answer()
        self.now += datetime.timedelta(minutes=5)
        self.sidecar().look()
        self.assertEqual(self.status(), first)

    def test_nothing_is_written_while_idle(self):
        """Test no request means no status file."""
        self.sidecar().look()
        self.assertEqual(os.listdir(self.data), [])

    def test_a_request_that_cannot_be_read_is_refused_and_logged_once(self):
        """Test each is left unanswered with one line in the log."""
        good = {"version": 1, "id": FIRST}
        cases = {
            "not JSON": "{",
            "a list": "[]",
            "another version": json.dumps({**good, "version": 2}),
            "a true version": json.dumps({**good, "version": True}),
            "no id": json.dumps({"version": 1}),
            "an odd id": json.dumps({**good, "id": "a\nb"}),
            "a long id": json.dumps({**good, "id": "a" * 65}),
            "too deep": "[" * 4000,
            "too large": json.dumps({**good, "pad": "x" * 5000}),
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.logged.clear()
                self.write(self.requests, "request.json", text)
                watcher = self.sidecar()
                watcher.look()
                watcher.look()
                self.assertEqual(len(self.logged), 1, self.logged)
                self.assertEqual(os.listdir(self.data), [])

    def test_a_link_or_a_pipe_is_not_a_request(self):
        """Test neither is followed nor waited on."""
        path = os.path.join(self.requests, "request.json")
        target = self.write(
            self.requests, "real", json.dumps({"version": 1, "id": "a"})
        )
        for make in (lambda: os.symlink(target, path), lambda: os.mkfifo(path)):
            make()
            self.sidecar().look()
            self.assertEqual(os.listdir(self.data), [])
            os.remove(path)


class TestDailyCap(SidecarCase):
    """Test the six runs a UTC day."""

    def test_the_seventh_request_of_a_day_is_not_run(self):
        """Test the count survives restarts and the last run is left as it was."""
        for number in range(6):
            self.now += datetime.timedelta(minutes=10)
            status = self.answer(request_id=f"r{number}")
            self.assertEqual(status["last_request"]["outcome"], "ran")
        self.archive = AssertionError("fetched")
        capped = self.answer(request_id="r6")
        self.assertEqual(capped["last_request"]["outcome"], "cap_reached")
        self.assertEqual(capped["last_request"]["id"], "r6")
        self.assertEqual(capped["last_run"], status["last_run"])
        self.assertEqual(len(capped["runs"]), 6)

    def test_a_new_day_starts_a_new_count(self):
        """Test yesterday's runs leave the list."""
        for number in range(6):
            self.answer(request_id=f"r{number}")
        self.now += datetime.timedelta(days=1)
        status = self.answer(request_id="r6")
        self.assertEqual(status["last_request"]["outcome"], "ran")
        self.assertEqual(status["runs"], ["2026-12-28T12:00:00Z"])

    def test_a_run_is_counted_before_it_starts(self):
        """Test a run that kills the container still uses one of the six."""
        seen = os.path.join(self.temporary, "seen")
        self.scrapes(
            f"import shutil; shutil.copy({self.data!r} + '/status.json', {seen!r})\n"
            + GOOD_RUN
        )
        self.answer()
        with open(seen) as f:
            during = json.load(f)
        self.assertEqual(during["running"], FIRST)
        self.assertEqual(during["runs"], ["2026-12-27T12:00:00Z"])
        self.assertIsNone(during["last_request"])

    def test_no_run_is_made_that_could_not_be_counted(self):
        """Test a status that cannot be written stops the run, not the loop."""
        self.ask()
        watcher = self.sidecar()
        with (
            patch.object(sidecar, "write_whole", side_effect=OSError("full")),
            patch.object(sidecar, "run_scraper") as run,
        ):
            with self.assertRaises(OSError):
                watcher.look()
            run.assert_not_called()

    def test_a_report_that_could_not_be_written_is_written_later(self):
        """Test the answer is kept, and the request is not run twice."""
        self.ask()
        watcher = self.sidecar()
        real, calls = sidecar.write_whole, []

        def write(path, data):
            calls.append(path)
            if path.endswith("status.json") and b'"outcome"' in data:
                raise OSError("full")
            real(path, data)

        with patch.object(sidecar, "write_whole", write):
            with self.assertRaises(OSError):
                watcher.look()
        self.archive = AssertionError("fetched")
        watcher.look()
        self.assertEqual(self.status()["last_request"]["outcome"], "ran")


class TestRestart(SidecarCase):
    """Test what a start does with the status it finds."""

    def test_a_run_cut_off_is_no_longer_running(self):
        """Test the stale id goes, and the count stays."""
        status = self.answer()
        status["running"] = SECOND
        self.write(self.data, "status.json", json.dumps(status))
        self.sidecar()
        self.assertIsNone(self.status()["running"])
        self.assertEqual(self.status()["runs"], status["runs"])

    def test_a_status_it_cannot_use_is_started_again(self):
        """Test another version, damage and wrong shapes."""
        for text in (
            "{",
            "[]",
            '{"version": 2}',
            '{"version": 1, "runs": 5}',
            json.dumps({**sidecar.new_status(), "runs": [5]}),
            json.dumps({**sidecar.new_status(), "last_request": "x"}),
        ):
            with self.subTest(text):
                self.write(self.data, "status.json", text)
                self.assertEqual(self.sidecar().status["runs"], [])
                self.assertIn("status.json", self.logged[-1])


class TestStopping(SidecarCase):
    """Test the end of the loop."""

    def test_a_stop_during_a_run_leaves_the_request_unanswered(self):
        """Test the scraper is stopped, nothing is published, a restart runs it."""
        self.scrapes("import time; time.sleep(60)")
        self.ask()
        watcher = self.sidecar()
        timer = threading.Timer(0.3, watcher.stop.set)
        timer.start()
        self.addCleanup(timer.join)
        began = time.monotonic()
        watcher.run()
        self.assertLess(time.monotonic() - began, 10)
        status = self.status()
        self.assertEqual((status["running"], status["last_request"]), (None, None))
        self.assertEqual(os.listdir(self.data), ["status.json"])
        self.assertEqual(os.listdir(self.temporary), [])
        self.scrapes(GOOD_RUN)
        self.sidecar().look()
        self.assertEqual(self.status()["last_request"]["id"], FIRST)

    def test_a_stop_before_the_scrape_starts_none(self):
        """Test a stop that arrives during the download."""
        self.ask()
        watcher = self.sidecar()
        watcher.stop.set()
        watcher.look()
        self.assertEqual(self.status()["runs"], [])

    def test_the_loop_outlives_an_error_of_the_disk(self):
        """Test it logs and looks again."""
        watcher = self.sidecar()
        looks = []

        def look():
            looks.append(1)
            if len(looks) == 2:
                watcher.stop.set()
            raise OSError("full")

        with patch.object(watcher, "look", look):
            with patch.object(sidecar, "POLL_SECONDS", 0.01):
                watcher.run()
        self.assertEqual(len(looks), 2)
        self.assertIn("full", self.logged[-1])

    def test_a_directory_it_cannot_use_ends_the_program(self):
        """Test a wrong mount is an error at the start, not a silent wait."""
        missing = os.path.join(self.data, "missing")
        for data, requests in ((missing, self.requests), (self.data, missing)):
            environment = {
                "SIDECAR_DATA_DIR": data,
                "SIDECAR_REQUESTS_DIR": requests,
            }
            with self.subTest(environment), patch.dict(os.environ, environment):
                with self.assertRaisesRegex(SystemExit, "missing"):
                    sidecar.main()

    def test_sigterm_ends_the_program_cleanly(self):
        """Test the real process: exit code 0, soon."""
        environment = {
            **os.environ,
            "SIDECAR_DATA_DIR": self.data,
            "SIDECAR_REQUESTS_DIR": self.requests,
        }
        process = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "sidecar.py")],
            env=environment,
            stdout=subprocess.PIPE,
            text=True,
        )
        with contextlib.closing(process.stdout):
            self.assertIn("waiting", process.stdout.readline())
            process.send_signal(signal.SIGTERM)
            self.assertEqual(process.wait(timeout=10), 0)

    def test_main_runs_the_loop(self):
        """Test main() hands the directories over and restores nothing."""
        environment = {
            "SIDECAR_DATA_DIR": self.data,
            "SIDECAR_REQUESTS_DIR": self.requests,
        }
        with (
            patch.dict(os.environ, environment),
            patch.object(sidecar.Sidecar, "run", autospec=True) as run,
            patch.object(sidecar.signal, "signal") as handled,
            patch.object(os, "umask") as umask,
        ):
            sidecar.main()
        [watcher] = run.call_args.args
        self.assertEqual(watcher.data_dir, self.data)
        self.assertEqual(handled.call_args_list[0].args[0], signal.SIGTERM)
        umask.assert_called_once_with(0o022)


class TestImageFiles(unittest.TestCase):
    """Test the lock and the Dockerfile keep what the README promises."""

    def read(self, *path):
        with open(os.path.join(ROOT, *path)) as f:
            return f.read()

    def test_the_lock_is_whole_and_has_no_browser(self):
        """Test every pin has a hash and every runtime requirement is met."""
        lock = self.read("sidecar", "requirements.lock")
        pins = re.split(r"\n(?=[a-z0-9])", re.sub(r"(?m)^\s*#.*\n", "", lock).strip())
        versions = {}
        for pin in pins:
            name, version = re.match(r"([\w.-]+)==([\w.]+)", pin).groups()
            self.assertIn("--hash=sha256:", pin, name)
            versions[name] = tuple(int(part) for part in version.split("."))
        self.assertNotIn("playwright", versions)
        floors = re.findall(
            r'(?m)^([\w-]+)>=([\d.]+)(?!.*< "3.11")', self.read("requirements.txt")
        )
        for name, floor in floors:
            if name not in ("playwright", "coverage"):
                with self.subTest(name):
                    wanted = tuple(int(part) for part in floor.split("."))
                    self.assertGreaterEqual(versions[name], wanted)

    def test_the_image_is_pinned_and_not_root(self):
        """Test the base digest, the hash check and the user."""
        dockerfile = self.read("sidecar", "Dockerfile")
        self.assertRegex(dockerfile, r"FROM python:3\.12-slim@sha256:[0-9a-f]{64}")
        self.assertIn("--require-hashes", dockerfile)
        self.assertIn("\nUSER 10001:10001\n", dockerfile)


if __name__ == "__main__":
    unittest.main()
