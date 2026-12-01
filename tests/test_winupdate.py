"""Updating an installed Windows worker (scope: docs/design/WINDOWS-UPDATE.md). The PowerShell cannot run here: the sequence, the rollback and the refusals are tested with a fake runner that answers by script."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from armada.setup import winupdate, wintools  # noqa: E402

URL = "https://github.com/example/project.git"
OLD, NEW = "a" * 40, "b" * 40


def result(**kw):
    return 0, "CT-RESULT " + json.dumps(kw)


class Fake:
    """A Windows computer that holds one release commit and one task."""

    def __init__(self, have=OLD, fetch_fails=False, restore_fails=False):
        self.have, self.kept, self.calls, self.fetch_fails, self.restore_fails = have, None, [], fetch_fails, restore_fails

    def __call__(self, argv, text):
        t = text
        if "robocopy.exe $prev $rel" in t:
            self.calls.append("restore")
            if self.restore_fails:
                return 1, "CT-ERROR " + json.dumps({"what": "release", "detail": "robocopy exit 9"})
            self.have = self.kept
            return result(restored=True)
        if "robocopy.exe $rel $prev" in t:
            self.calls.append("snapshot")
            self.kept = self.have
            return result(commit=self.have, kept="x")
        if "fetch -q --depth 1" in t:
            self.calls.append("fetch")
            if self.fetch_fails:
                return 1, "CT-ERROR " + json.dumps({"what": "release", "detail": "the fetch failed: no route"})
            self.have = NEW
            return result(commit=NEW, path="p", changed=True)
        if "Start-ScheduledTask" in t:
            self.calls.append("start")
            return result(task="t", started=True)
        if "Stop-ScheduledTask" in t:
            self.calls.append("stop")
            return result(task="t", processes=[])
        if "rev-parse HEAD" in t:
            self.calls.append("installed")
            return result(commit=self.have)
        raise AssertionError("unexpected script: " + t[:100])


class Update(unittest.TestCase):
    def test_a_good_update_stops_keeps_swaps_starts_and_tests_in_that_order(self):
        f = Fake()
        r = winupdate.update(f, URL, NEW, lambda: (True, ""))
        self.assertEqual(f.calls, ["installed", "stop", "snapshot", "fetch", "start"])
        self.assertEqual((r["changed"], r["rolled_back"], f.have), (True, False, NEW))

    def test_the_same_commit_changes_nothing_and_stops_nothing(self):
        f = Fake(have=NEW)
        r = winupdate.update(f, URL, NEW, lambda: self.fail("no self-test needed"))
        self.assertEqual((f.calls, r["changed"]), (["installed"], False))

    def test_a_failed_self_test_puts_the_previous_release_back_and_says_the_real_error(self):
        f = Fake()
        r = winupdate.update(f, URL, NEW, lambda: (False, "win-status: exit 1 ImportError"))
        self.assertEqual((r["rolled_back"], f.have), (True, OLD))
        self.assertIn("ImportError", r["detail"])
        self.assertEqual(f.calls[-3:], ["stop", "restore", "start"])

    def test_a_failed_fetch_rolls_back_and_restarts_the_old_worker(self):
        f = Fake(fetch_fails=True)
        r = winupdate.update(f, URL, NEW, lambda: self.fail("never reached"))
        self.assertEqual((r["rolled_back"], f.have, f.calls[-1]), (True, OLD, "start"))
        self.assertIn("no route", r["detail"])

    def test_when_the_rollback_fails_too_the_error_names_both_and_where_the_copy_is(self):
        f = Fake(restore_fails=True)
        with self.assertRaises(wintools.WinToolsError) as e:
            winupdate.update(f, URL, NEW, lambda: (False, "boom"))
        self.assertIn("boom", e.exception.detail)
        self.assertIn("release.previous", e.exception.detail)

    def test_the_scripts_copy_into_the_folder_and_never_delete_it(self):
        for s in (winupdate.snapshot_script(), winupdate.restore_script()):
            self.assertIn("/COPY:D", s)
            self.assertNotIn("Remove-Item -Recurse -Force $rel", s)
            self.assertTrue(s.endswith("}\n\n"))

    def test_a_folder_that_could_carry_a_quote_is_refused(self):
        with self.assertRaises(Exception):
            winupdate.snapshot_script("C:\\x'; calc; '")


if __name__ == "__main__":
    unittest.main()
