"""arm-run from a folder it cannot read, or that was deleted: a plain refusal, never a traceback. The errors are patched in, so the result does not depend on the Python version or on running as root."""
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import support  # noqa: F401
from armada.client import cli, here, offload, submit
from armada.client.repo import ClientError

REAL_STAT = os.stat
DENIED = PermissionError(13, "Permission denied")
GONE = FileNotFoundError(2, "No such file or directory")


def denied_under(folder):
    """os.stat that refuses everything inside `folder`, as the system does for a folder with no permissions."""
    def fake(path, *a, **kw):
        if str(path).startswith(str(folder) + os.sep):
            raise DENIED
        return REAL_STAT(path, *a, **kw)
    return mock.patch("os.stat", fake)


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = Path(t.name).resolve()
        (self.d / "par" / "child").mkdir(parents=True)

    def at(self, folder):
        return mock.patch("os.getcwd", return_value=str(folder))

    def code(self, fn, *a, **kw):
        with self.assertRaises(ClientError) as cm:
            fn(*a, **kw)
        return cm.exception.facts[-1][1]


class CurrentFolder(Base):
    def test_unreadable_folder_unreadable_parent_and_deleted_folder_are_refused(self):
        child = self.d / "par" / "child"
        for closed in (child, self.d / "par"):
            with self.at(child), denied_under(closed):
                self.assertEqual(self.code(here.find), "folder.unreadable")
        with mock.patch("os.getcwd", side_effect=GONE):
            self.assertEqual(self.code(here.find), "folder.unreadable")

    def test_a_pin_file_that_cannot_be_looked_at_is_not_taken_for_absent(self):
        with denied_under(self.d / "par"):
            self.assertEqual(self.code(here.find, self.d / "par" / "child"), "folder.unreadable")

    def test_a_folder_without_a_file_still_walks_up(self):
        (self.d / here.FILE).write_text('worker = "w"\n')
        self.assertEqual(here.find(self.d / "par" / "child"), self.d / here.FILE)

    def test_use_prints_the_code_and_the_real_error(self):
        out = io.StringIO()
        with mock.patch("os.getcwd", side_effect=GONE), redirect_stderr(out), redirect_stdout(out):
            rc = cli.main(["use"], ctx=mock.Mock(), cfg=None)
        self.assertEqual(rc, 2, out.getvalue())
        self.assertIn("folder.unreadable", out.getvalue())
        self.assertIn("No such file or directory", out.getvalue())

    def test_typed_options_do_not_ask_for_the_folder_but_a_saved_recipe_does(self):
        with mock.patch("os.getcwd", side_effect=GONE):
            self.assertFalse(offload.use_recipe({"dir": "."}, "/abs", None, None, None)[4])
            self.assertEqual(self.code(offload.use_recipe, {"dir": "."}, None, None, None, None), "folder.unreadable")
            (self.d / "a.txt").write_text("a")
            self.assertEqual(list(submit.collect_dir(str(self.d), submit.file_limits(None))), ["a.txt"])
            self.assertEqual(self.code(submit.collect_dir, "rel", submit.file_limits(None)), "folder.unreadable")


class NamedPaths(Base):
    def test_a_missing_unreadable_or_binary_file_is_refused_by_name(self):
        self.assertEqual(self.code(cli.add_named_file, {}, self.d / "nope", False), "files.unreadable")
        with mock.patch.object(Path, "read_text", side_effect=DENIED):
            self.assertEqual(self.code(cli.add_named_file, {}, self.d / "x", False), "files.unreadable")
        (self.d / "bin").write_bytes(b"\xff\xfe\x00")
        self.assertEqual(self.code(cli.add_named_file, {}, self.d / "bin", False), "files.not_text")

    def test_an_unreadable_dir_is_refused_not_reported_as_empty(self):
        with mock.patch("os.listdir", side_effect=DENIED):
            self.assertEqual(self.code(submit.collect_dir, str(self.d), submit.file_limits(None)), "files.dir.unreadable")


if __name__ == "__main__":
    unittest.main()
