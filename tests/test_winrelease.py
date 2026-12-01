"""The Windows release fetch (scope: docs/design/WINDOWS-RELEASE-FETCH.md). The PowerShell cannot run here, so its text is checked for the decisions that matter, and the Python around it is run."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from armada.setup import winrelease, wintools  # noqa: E402

URL = "https://github.com/example/project.git"
SHA = "a" * 40


class Script(unittest.TestCase):
    s = winrelease.fetch_script(URL, SHA)

    def test_it_fetches_exactly_that_commit_and_refuses_any_other(self):
        self.assertIn(f"fetch -q --depth 1 '{URL}' '{SHA}'", self.s)
        self.assertIn(f"-ne '{SHA}'", self.s)
        self.assertIn("refused, nothing is kept", self.s)

    def test_a_failed_fetch_leaves_the_release_that_works(self):
        self.assertIn("$new = $dest + '.new'", self.s)
        self.assertLess(self.s.index("refused, nothing is kept"), self.s.index("robocopy.exe"))                 # the old one is touched only after the new one is verified

    def test_the_release_is_copied_into_the_existing_folder_not_swapped_so_the_workers_access_survives(self):
        self.assertIn("robocopy.exe $new $dest /MIR /COPY:D /DCOPY:D", self.s)
        self.assertNotIn("Move-Item $new $dest", self.s)
        self.assertNotIn("Remove-Item -Recurse -Force $dest", self.s)                                             # the folder itself (and its access rules) is never deleted
        self.assertIn("-ge 8", self.s)                                                                           # robocopy: 0 to 7 are success codes

    def test_the_same_commit_again_changes_nothing(self):
        self.assertIn("if ($have -ne '" + SHA + "')", self.s)

    def test_git_comes_from_the_machine_or_the_tools_folder_and_stderr_does_not_stop_it(self):
        self.assertIn("Get-Command git", self.s)
        self.assertIn("git\\cmd\\git.exe", self.s)
        self.assertIn("$ErrorActionPreference = 'Continue'", self.s)

    def test_the_script_ends_with_a_blank_line(self):
        self.assertTrue(self.s.endswith("}\n\n"))

    def test_only_an_https_source_a_full_commit_and_a_plain_folder_get_into_the_script(self):
        for bad in ("http://x.example/p.git", "https://x.example/p.git'; rm", "git@github.com:a/b.git", ""):
            with self.assertRaises(ValueError):
                winrelease.fetch_script(bad, SHA)
        for bad in ("abc", "A" * 40, SHA + "0", "", "a" * 39 + "'"):
            with self.assertRaises(ValueError):
                winrelease.fetch_script(URL, bad)
        for bad in (r"C:\..\x", "C:\\x'y", "relative"):
            with self.assertRaises(ValueError):
                winrelease.fetch_script(URL, SHA, bad)


class Fetch(unittest.TestCase):
    def test_the_result_line_is_read_and_the_script_goes_on_standard_input(self):
        seen = []

        def runner(argv, text):
            seen.append((argv, text))
            return 0, 'noise\nCT-RESULT {"commit": "' + SHA + '", "path": "C:\\\\r", "changed": false}\n'
        got = winrelease.fetch(runner, URL, SHA)
        self.assertEqual((got["commit"], got["changed"]), (SHA, False))
        self.assertEqual(seen[0][0], wintools.POWERSHELL)
        self.assertIn(SHA, seen[0][1])

    def test_an_error_line_keeps_gits_own_words(self):
        with self.assertRaises(wintools.WinToolsError) as e:
            winrelease.fetch(lambda a, t: (1, 'CT-ERROR {"what": "release", "detail": "the fetch failed: not our ref"}'), URL, SHA)
        self.assertEqual((e.exception.what, "not our ref" in e.exception.detail), ("release", True))



def _git(cwd, *a, **kw):
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True, **kw).stdout.strip()


class Signed(unittest.TestCase):
    """select_verified against a real repository and real SSH-signed tags (S28: a moved or unsigned tag must never choose what a Windows worker runs)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.d = Path(self._tmp.name)
        for n in ("good", "other"):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", n, "-f", str(self.d / n)], check=True)
        self.signers = self.d / "allowed_signers"
        self.signers.write_text("release-signer " + (self.d / "good.pub").read_text())
        self.repo = self.d / "src"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        for k, v in (("user.name", "t"), ("user.email", "nobody"), ("commit.gpgsign", "false")):
            _git(self.repo, "config", k, v)

    def tearDown(self):
        self._tmp.cleanup()

    def commit(self, text):
        (self.repo / "f").write_text(text)
        _git(self.repo, "add", "f")
        _git(self.repo, "commit", "-q", "-m", text)
        return _git(self.repo, "rev-parse", "HEAD")

    def tag(self, name, key=None):
        if key:
            _git(self.repo, "-c", "gpg.format=ssh", "-c", f"user.signingkey={self.d / (key + '.pub')}", "tag", "-s", "-m", name, name)
        else:
            _git(self.repo, "tag", name)                                               # lightweight: carries no signature at all

    def pick(self, **kw):
        return winrelease.select_verified(str(self.repo), self.signers, **kw)

    def test_the_newest_signed_tag_wins_and_its_commit_is_the_tagged_one(self):
        old = self.commit("1")
        self.tag("release-win-0.1.0", "good")
        new = self.commit("2")
        self.tag("release-win-0.2.0", "good")
        self.commit("3")                                                               # later commits that no tag points to are never chosen
        got = self.pick()
        self.assertEqual((got["tag"], got["commit"]), ("release-win-0.2.0", new))
        self.assertNotEqual(got["commit"], old)

    def test_a_newer_tag_that_is_unsigned_or_signed_by_an_untrusted_key_is_skipped_and_named(self):
        ok = self.commit("1")
        self.tag("release-win-0.1.0", "good")
        self.commit("2")
        self.tag("release-win-0.2.0")                                                  # lightweight
        self.commit("3")
        self.tag("release-win-0.3.0", "other")                                         # signed, but not by a trusted key
        got = self.pick()
        self.assertEqual((got["tag"], got["commit"]), ("release-win-0.1.0", ok))
        self.assertEqual(sorted(got["skipped"]), ["release-win-0.2.0", "release-win-0.3.0"])

    def test_when_no_tag_verifies_nothing_is_chosen_and_the_tags_are_named(self):
        self.commit("1")
        self.tag("release-win-0.1.0", "other")
        got = self.pick()
        self.assertNotIn("tag", got)
        self.assertEqual(got["skipped"], ["release-win-0.1.0"])

    def test_a_missing_trust_list_chooses_nothing(self):
        self.commit("1")
        self.tag("release-win-0.1.0", "good")
        self.signers.unlink()
        self.assertEqual(self.pick().get("no_signers"), True)

    def test_linux_tags_are_never_chosen(self):
        self.commit("1")
        self.tag("release-0.9.0", "good")
        self.assertEqual(set(self.pick()) - {"checked"}, set())

    def test_an_unreachable_source_says_why(self):
        got = winrelease.select_verified(str(self.d / "nowhere"), self.signers)
        self.assertIn("error", got)


class Installer(unittest.TestCase):
    """The installer stops, with a plain refusal, before anything is run on the Windows computer."""

    def test_it_refuses_without_a_trust_list_or_a_trusted_tag(self):
        from armada.setup import winsetup
        from armada.setup.server import SetupError as ClientError
        with tempfile.TemporaryDirectory() as t:
            for entry, title in (({"checked": 1, "skipped": ["release-win-0.2.0"]}, "signed by a trusted key"),):
                inst = winsetup.WindowsInstaller(Path(t) / "c.toml", Path(t) / "home", "w", "192.0.2.1", "me", {}, run=lambda a, b: self.fail("touched the computer"),
                                                 find_release=lambda url, platform=None, e=entry: e)
                with self.assertRaises(ClientError) as e:
                    inst.release(type("C", (), {"updates": type("U", (), {"source": "https://example.invalid/p.git"})()})())
                self.assertIn(title, str(e.exception).lower() + " " + e.exception.title.lower())

    def test_a_lower_signed_tag_is_installed_when_a_newer_one_is_skipped_and_the_skip_is_said(self):
        from armada.setup import winsetup
        with tempfile.TemporaryDirectory() as t:
            rel = {"checked": 1, "tag": "release-win-0.1.0", "commit": "c" * 40, "skipped": ["release-win-0.2.0"]}
            inst = winsetup.WindowsInstaller(Path(t) / "c.toml", Path(t) / "home", "w", "192.0.2.1", "me", {}, run=lambda a, b: self.fail("touched"), find_release=lambda url, platform=None: rel)
            got = inst.release(type("C", (), {"updates": type("U", (), {"source": "https://example.invalid/p.git"})()})())
            self.assertEqual(got, ("release-win-0.1.0", "c" * 40))
            self.assertTrue(any(r[0] == "release tag" and "release-win-0.2.0" in r[2] for r in inst.report))

if __name__ == "__main__":
    unittest.main()


class Choose(unittest.TestCase):
    LS = type("R", (), {"returncode": 0, "stdout": f"{'d' * 40}\trefs/tags/release-win-0.3.0\n", "stderr": ""})()

    def test_without_a_trust_list_nothing_is_chosen_and_the_network_is_not_asked(self):
        with tempfile.TemporaryDirectory() as t:
            got = winrelease.choose_release("https://example.invalid/p.git", Path(t) / "nope", run=lambda *a, **k: self.fail("asked"))
            self.assertEqual((got.get("no_signers"), "tag" in got), (True, False))

    def test_allow_unverified_uses_the_newest_tag_and_says_so(self):
        with tempfile.TemporaryDirectory() as t:
            got = winrelease.choose_release("https://example.invalid/p.git", Path(t) / "nope", run=lambda *a, **k: self.LS, allow_unverified=True)
            self.assertEqual((got["tag"], got["verified"]), ("release-win-0.3.0", False))

    def test_a_list_that_exists_is_obeyed_even_with_allow_unverified(self):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "s").write_text("")
            got = winrelease.choose_release("https://example.invalid/p.git", Path(t) / "s", run=lambda *a, **k: type("R", (), {"returncode": 1, "stdout": "", "stderr": "x"})(), allow_unverified=True)
            self.assertNotIn("tag", got)                                                  # no verified tag, no release

    def test_the_steps_name_the_list_and_the_flag(self):
        steps = " ".join(winrelease.trust_list_steps("/h/allowed_signers"))
        self.assertIn("> /h/allowed_signers", steps)
        self.assertIn("--allow-unverified", steps)
