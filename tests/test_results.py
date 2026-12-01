import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402,F401  (points HOME at a throwaway folder)
from armada import results  # noqa: E402

TRACE = ("." * 50 + "Exception in thread Thread-2 (<lambda>):\nTraceback (most recent call last):\n"
         '  File "/usr/lib/python3.14/urllib/request.py", line 1321, in do_open\n    h.request()\n'
         "OSError: [Errno 101] Network is unreachable\n\nDuring handling of the above exception, another exception occurred:\n\n"
         'Traceback (most recent call last):\n  File "/var/lib/example/state/work/x/t.py", line 37, in <lambda>\n    go()\n'
         "urllib.error.URLError: <urlopen error [Errno 101] Network is unreachable>\nE\nRan 12 tests in 1.2s\n\nFAILED (errors=2)\n")


class Shaping(unittest.TestCase):
    def test_declared_json_keys_only(self):
        cls = {"output_keys": ["ok", "load"]}
        text, note = results.shape_output(cls, json.dumps({"ok": 1, "load": 0.2, "secret": "x"}), 100_000)
        self.assertEqual(json.loads(text), {"ok": 1, "load": 0.2})
        self.assertIn("1 undeclared output field not published", note)
        text, note = results.shape_output(cls, "not json", 100_000)
        self.assertEqual((text, "declared JSON shape" in note), ("", True))
        text, note = results.shape_output(cls, "[1, 2]", 100_000)                              # valid JSON, but not an object
        self.assertEqual(text, "")
        self.assertEqual(results.shape_output(cls, json.dumps({"ok": 1}), 100_000)[1], "")        # nothing dropped: no note

    def test_length_caps(self):
        text, _ = results.shape_output({"output_max_chars": 10}, "x" * 50, 100_000)
        self.assertEqual(text, "x" * 10 + "\n[truncated]")
        text, _ = results.shape_output({}, "x" * 100_001, 100_000)                           # the registry-wide default applies
        self.assertTrue(text.endswith("[truncated]"))
        self.assertEqual(results.shape_output({}, "short", 100_000), ("short", ""))


class FailureSummary(unittest.TestCase):
    def test_only_the_top_level_messages_are_kept_never_the_frames(self):
        out = results.failure_summary(TRACE)
        self.assertEqual(out.split("\n"), ["OSError: [Errno 101] Network is unreachable",
                                           "urllib.error.URLError: <urlopen error [Errno 101] Network is unreachable>",
                                           "Ran 12 tests in 1.2s", "FAILED (errors=2)"])
        for leaked in ("Traceback", "/var/lib/example", "/usr/lib/python", "File "):
            self.assertNotIn(leaked, out)

    def test_build_errors_without_a_traceback(self):
        self.assertEqual(results.failure_summary("compiling...\nld: cannot find -lfoo\nmake: *** [all] Error 1\n"),
                         "ld: cannot find -lfoo\nmake: *** [all] Error 1")

    def test_when_nothing_matches_the_last_lines_are_sent(self):
        self.assertEqual(results.failure_summary("a\nb\nc\nd\ne\nf\ng\n"), "c\nd\ne\nf\ng")
        self.assertEqual(results.failure_summary(""), "")
        self.assertEqual(results.failure_summary(None), "")

    def test_a_long_list_is_cut_and_says_how_many_were_left_out(self):
        text = "\n".join(f"ValueError: problem number {i}" for i in range(12))
        out = results.failure_summary(text, max_lines=8, where="in the kept output")
        self.assertEqual(len(out.splitlines()), 9)
        self.assertTrue(out.endswith("[4 more error lines in the kept output]"))

    def test_lines_are_capped_and_repeats_dropped(self):
        out = results.failure_summary("ValueError: " + "x" * 500 + "\nValueError: same\nValueError: same\n", max_len=40)
        self.assertEqual(out.splitlines()[0], ("ValueError: " + "x" * 500)[:40])
        self.assertEqual(out.count("ValueError: same"), 1)


class Keeping(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.keeper = results.OutputKeeper(self.state, keep_days=30, keep_chars=1000)

    def test_full_output_is_kept_privately_and_capped(self):
        self.keeper.keep("job-keep1", TRACE * 3)
        f = self.state / "output" / "job-keep1.txt"
        self.assertEqual(oct(f.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct((self.state / "output").stat().st_mode & 0o777), "0o700")
        self.assertEqual(len(f.read_text()), 1000)
        self.assertEqual(self.keeper.read("job-keep1"), (TRACE * 3)[:1000])

    def test_reading_cannot_wander_outside_the_folder(self):
        self.keeper.keep("job-keep1", "x")
        (self.state / "secret.txt").write_text("nope")
        for bad in ("../secret", "job-keep1/../../secret", "", None, "JOB", "a"):
            self.assertIsNone(self.keeper.read(bad), repr(bad))
        self.assertIsNone(self.keeper.read("job-nokept"))

    def test_listing_newest_first_and_pruning_by_age(self):
        self.keeper = results.OutputKeeper(self.state)                                         # default cap: a 2 KB file stays 2 KB
        for jid, age_days in (("job-old1", 40), ("job-new1", 1), ("job-mid1", 10)):
            self.keeper.keep(jid, "x" * 2048)
            t = time.time() - age_days * 86400
            os.utime(self.state / "output" / f"{jid}.txt", (t, t))
        names = [n for n, *_ in self.keeper.listing()]
        self.assertEqual(names, ["job-new1", "job-mid1", "job-old1"])
        self.assertEqual(self.keeper.listing()[0][1], 2)                                      # size in KB
        self.assertEqual(self.keeper.prune(), 1)
        self.assertEqual([n for n, *_ in self.keeper.listing()], ["job-new1", "job-mid1"])

    def test_empty_folder(self):
        self.assertEqual(self.keeper.listing(), [])
        self.assertEqual(self.keeper.prune(), 0)


class KeepingSucceeded(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.keeper = results.OutputKeeper(self.state, ok_days=7, ok_job_kb=1, ok_total_mb=1)
        self.dir = self.state / "output"

    def test_kept_private_and_served(self):
        self.assertEqual(self.keeper.keep_ok("job-ok01", "all fine\n"), 0)
        f = self.dir / "job-ok01.ok.txt"
        self.assertEqual((oct(f.stat().st_mode & 0o777), oct(self.dir.stat().st_mode & 0o777)), ("0o600", "0o700"))
        self.assertEqual(self.keeper.read("job-ok01"), "all fine\n")
        self.assertEqual(self.keeper.read_ok("job-ok01"), ("all fine\n", 0))
        self.assertEqual([(n, kind) for n, _, _, kind in self.keeper.listing()], [("job-ok01", "succeeded")])

    def test_a_job_over_the_cap_keeps_its_head_and_says_how_much_was_cut(self):
        self.assertEqual(self.keeper.keep_ok("job-big1", "a" * 1500 + "TAIL"), 480)
        text, cut = self.keeper.read_ok("job-big1")
        self.assertEqual((len(text), cut, "TAIL" in text), (1024, 480, False))
        self.assertEqual(oct((self.dir / "job-big1.ok.cut").stat().st_mode & 0o777), "0o600")

    def test_expiry_by_age_leaves_failed_output_on_its_own_clock(self):
        self.keeper.keep("job-bad01", "boom")
        self.keeper.keep_ok("job-old01", "x")
        self.keeper.keep_ok("job-new01", "y")
        t = time.time() - 8 * 86400
        for n in ("job-bad01.txt", "job-old01.ok.txt"):
            os.utime(self.dir / n, (t, t))
        self.assertEqual(self.keeper.prune(), 1)                                              # 8 days: past 7 for success, inside 30 for failure
        self.assertIsNone(self.keeper.read("job-old01"))
        self.assertEqual((self.keeper.read("job-bad01"), self.keeper.read("job-new01")), ("boom", "y"))

    def test_the_oldest_goes_first_when_the_total_is_over(self):
        keeper = results.OutputKeeper(self.state, ok_job_kb=600, ok_total_mb=1)
        for i, age in enumerate((3, 1, 2)):
            keeper.keep_ok(f"job-t{i}00", "z" * 500_000)
            t = time.time() - age * 3600
            os.utime(self.dir / f"job-t{i}00.ok.txt", (t, t))
        keeper.prune_ok_total()
        self.assertEqual(sorted(n for n, *_ in keeper.listing()), ["job-t100", "job-t200"])  # the 3-hour-old one went, 1.5 MB was over 1 MB

    def test_a_cut_marker_goes_with_its_file(self):
        keeper = results.OutputKeeper(self.state, ok_job_kb=1, ok_total_mb=1)
        keeper.keep_ok("job-big1", "a" * 5000)
        os.utime(self.dir / "job-big1.ok.txt", (1, 1))
        keeper.prune()
        self.assertEqual(list(self.dir.glob("job-big1*")), [])

    def test_zero_days_keeps_nothing(self):
        off = results.OutputKeeper(self.state, ok_days=0)
        self.assertIsNone(off.keep_ok("job-off01", "x"))
        self.assertIsNone(off.read("job-off01"))

    def test_the_id_cannot_wander(self):
        self.keeper.keep_ok("job-ok01", "x")
        for bad in ("../job-ok01", "", None, "job-ok01/.."):
            self.assertIsNone(self.keeper.read_ok(bad), repr(bad))


if __name__ == "__main__":
    unittest.main()
