"""arm-setup install: one command from your computer. A fake SSH connection and a fake local machine record everything; real git repositories stand in for GitHub."""
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from support import RepoFixture, sh  # noqa: F401  (support sets HOME to a throwaway folder)
from test_setup import OS_RELEASE, FakeHost, cfg_of  # noqa: E402

from armada import config
from armada.admin.ssh import Ssh
from armada.client.repo import ClientError
from armada.setup import cli as setup_cli
from armada.setup import install, keys, toml_out
from armada.setup.host import Result
from armada.setup.server import EXIT_WAITING, SetupError

QUEUE_PUB = "ssh-ed25519 QQQQQQQQ armada-queue"
RESULTS_PUB = "ssh-ed25519 RRRRRRRR armada-results"
REMOTE = "/tmp/arm-install.AbC123"
GIVEN = {"server.host": "worker.example", "server.admin_user": "admin", "github.owner": "someone"}


class FakeProc:
    """A server-half process that runs for a few polls, publishing its deploy keys on the way, then exits with `rc`."""

    def __init__(self, ssh, rc, publish_after=2, polls=6):
        self.ssh, self.rc, self.publish_after, self.polls, self.n, self.returncode = ssh, rc, publish_after, polls, 0, None
        self.stopped = []

    def terminate(self):
        self.stopped.append("terminate")
        self.returncode = -15

    def wait(self, timeout=None):
        self.stopped.append("wait")

    def kill(self):
        self.stopped.append("kill")

    def poll(self):
        self.n += 1
        if self.n == 1:
            self.ssh.exists.add(REMOTE + "/.authenticated")                 # the password was entered: the remote shell leaves this marker
        if self.n == self.publish_after:
            self.ssh.files["/etc/armada/deploy-keys/queue.pub"] = QUEUE_PUB + "\n"
            self.ssh.files["/etc/armada/deploy-keys/results.pub"] = RESULTS_PUB + "\n"
        if self.n >= self.polls:
            self.returncode = self.rc
            return self.rc
        return None


class FakeSsh:
    host, user = "worker.example", "admin"
    target = "admin" + "@" + "worker.example"
    quote = staticmethod(Ssh.quote)

    def __init__(self, os_release=OS_RELEASE, rc=0, connect=True):
        self.files = {"/etc/os-release": os_release, "/proc/meminfo": "MemTotal:        8000000 kB\n", "/proc/cpuinfo": "processor : 0\nprocessor : 1\n"}
        self.exists = {"/run/systemd/system"}
        self.calls, self.sent, self.popen_calls, self.rc, self.connect = [], [], [], rc, connect

    def capture(self, remote, timeout=None):
        self.calls.append(remote)
        if not self.connect:
            raise ClientError("Could not connect to worker.example", "Permission denied (publickey)")
        parts = shlex.split(remote.replace("2>/dev/null", "").strip()) if "mktemp" not in remote else ["mktemp"]
        if parts[:1] == ["cat"]:
            text = self.files.get(parts[1])
            return subprocess.CompletedProcess(remote, 0 if text is not None else 1, text or "", "")
        if parts[:2] == ["test", "-e"]:
            return subprocess.CompletedProcess(remote, 0 if parts[2] in self.exists else 1, "", "")
        if parts[:1] == ["mktemp"]:
            return subprocess.CompletedProcess(remote, 0, REMOTE + "\n", "")
        if remote.startswith("env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="):
            return subprocess.CompletedProcess(remote, 0, "PREVIEW OUTPUT\n", "")
        return subprocess.CompletedProcess(remote, 0, "", "")

    def interactive(self, remote):
        self.interactive_calls = getattr(self, "interactive_calls", []) + [remote]
        return 0

    def send(self, remote, data):
        self.sent.append((remote, data))
        return subprocess.CompletedProcess(remote, 0, b"", b"")

    def popen(self, remote, tty=True):
        self.popen_calls.append((remote, tty))
        self.procs = getattr(self, "procs", []) + [FakeProc(self, self.rc)]
        return self.procs[-1]


class InstallBase(RepoFixture):
    def setUp(self):
        super().setUp()
        self.said, self.machine = [], FakeHost(env={"HOME": str(self.tmp / "me"), "TOOLS": "git ssh gh"})
        self.machine.replies["gh repo view"] = Result(0)
        self.machine.replies["gh repo deploy-key list"] = Result(0, "[]")
        self.ssh = FakeSsh()
        self.verified = []
        self.repos.clone_all = lambda home: [("exists", str(self.repos.queue)), ("exists", str(self.repos.results))]

    def installer(self, ssh=None, **kw):
        ssh = ssh or self.ssh
        kw.setdefault("archive", lambda src: (b"TARDATA", "a" * 40, False))
        self.interactive_calls = []
        kw.setdefault("interactive", lambda argv: (self.interactive_calls.append(argv), (0, ""))[1])       # never runs a real command on the machine the tests run on
        return install.Installer(self.tmp, ssh_factory=lambda h, u, p: ssh, local=self.machine, say=self.said.append, given={**GIVEN, **kw.pop("given", {})},
                                 use_defaults=True, repos_factory=lambda cfg: self.repos, poll_s=1, sleep=lambda s: None,
                                 verify=kw.pop("verify", lambda cfg: self.verified.append(cfg.github.owner) or True), home=self.tmp / "client-home", **kw)

    def ran_local(self, prefix):
        return self.machine.ran(prefix)


class HappyPath(InstallBase):
    def test_one_command_does_both_sides_and_the_deploy_keys_and_a_first_job(self):
        inst = self.installer()
        inst.run_all()
        # this side
        self.assertTrue(self.machine.exists(self.machine.env["HOME"] + "/.config/armada/armada.toml"))
        # the release and the answers went to a private folder on the server, and only there
        sent = dict(self.ssh.sent)
        self.assertEqual(sent[f"tar -xf - -C {REMOTE}"], b"TARDATA")
        self.assertIn(f"cat > {REMOTE}/answers.toml", sent)
        # the server half ran under sudo, over a terminal, waiting for the keys, from exactly that commit
        remote, tty = self.ssh.popen_calls[0]
        self.assertTrue(tty)
        self.assertTrue(remote.startswith("sh -c "))
        self.assertIn("sudo -p", remote)                                    # the password is asked first, with a prompt that says what it is
        self.assertIn(f"-v; sudo -n true && touch {REMOTE}/.authenticated && sudo env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH={REMOTE}/src python3 -m armada.setup server", remote)
        for piece in ("--apply", "--no-banner", "--wait-for-keys 900", f"--answers {REMOTE}/answers.toml", f"--rev {'a' * 40}", f"--source {REMOTE}", f"--address {self.ssh.host}"):
            self.assertIn(piece, remote)
        # the keys went to GitHub with the right access, without anyone copying them
        adds = self.ran_local("gh repo deploy-key add")
        self.assertEqual(len(adds), 2)
        by_repo = {a[a.index("-R") + 1]: a for a in adds}
        self.assertNotIn("--allow-write", by_repo["someone/armada-queue"])
        self.assertIn("--allow-write", by_repo["someone/armada-results"])
        self.assertEqual(by_repo["someone/armada-queue"][by_repo["someone/armada-queue"].index("-t") + 1], "armada-server")
        # the working folder was removed and the first job was sent
        self.assertIn(f"rm -rf {REMOTE}", self.ssh.calls)
        self.assertEqual(self.verified, ["someone"])
        self.assertTrue(any("deploy key for someone/armada-queue" in line and "read-only" in line for line in self.said))
        self.assertTrue(any("deploy key for someone/armada-results" in line and "read and write" in line for line in self.said))

    def test_setting_up_again_for_direct_ignores_the_deploy_keys_an_earlier_github_install_left_on_the_server(self):
        """Seen on a real machine: an install that used GitHub, set up again for Direct, printed 'could not add the queue deploy key ... on None/...' because the old key files were still there."""
        self.ssh.files["/etc/armada/deploy-keys/queue.pub"] = QUEUE_PUB + "\n"
        self.ssh.files["/etc/armada/deploy-keys/results.pub"] = RESULTS_PUB + "\n"
        self.installer(given={"transport.kind": "direct"}).run_all()
        self.assertEqual(self.ran_local("gh repo deploy-key"), [])
        self.assertFalse([line for line in self.said if "deploy key" in line and "ERROR" in line], self.said)

    def test_a_direct_setup_whose_clones_fail_stops_the_job_loop_says_the_real_reason_and_sends_no_first_job(self):
        """Seen on a real machine: 'detected dubious ownership' on the mailbox, then eight retries of a first job against a computer that was not set up."""
        class Dead(Exception):
            why = "fatal: detected dubious ownership in repository at '/var/lib/arm2-mail/results.git'"
            steps = []
        self.repos.clone_all = lambda home: (_ for _ in ()).throw(Dead("clone failed"))
        with self.assertRaises(install.SetupError) as e:
            self.installer(given={"transport.kind": "direct"}).run_all()
        self.assertIn("cannot read the worker's mailbox", e.exception.title)
        self.assertIn("dubious ownership", e.exception.why)                                         # the machine's own message
        self.assertTrue([c for c in self.ssh.calls if "systemctl disable --now" in c and "fetch.timer" in c], self.ssh.calls)      # the worker's job loop was stopped
        self.assertTrue(any("job loop was stopped" in step for step in e.exception.steps))
        self.assertEqual(self.verified, [])                                                         # and no first job was attempted against it

    def test_once_the_answers_say_the_worker_has_no_ipv6_this_computer_connects_to_it_over_ipv4_only(self):
        """Seen on a real worker: 30 s per connection while ssh waited out two dead IPv6 addresses."""
        inst = self.installer(given={"network.ipv6": "disabled"})
        inst.run_all()
        self.assertEqual(getattr(self.ssh, "family", None), "inet")

    def test_after_the_workers_ipv6_is_switched_off_its_name_is_asked_for_again_over_ipv4_and_the_address_is_said(self):
        asked = []
        inst = self.installer(given={"network.ipv6": "disabled"}, resolve4=lambda host, port: asked.append((host, port)) or "192.0.2.50")
        inst.run_all()
        self.assertEqual(asked, [("worker.example", 22)])
        self.assertTrue(any(r[0] == "connection" and r[1] == "ok" and "192.0.2.50" in r[2] for r in inst.report), inst.report)

    def test_a_name_with_no_ipv4_address_is_said_plainly_when_the_worker_has_no_ipv6(self):
        def none(host, port):
            raise OSError("Name or service not known")
        inst = self.installer(given={"network.ipv6": "disabled"}, resolve4=none)
        inst.run_all()
        row = [r for r in inst.report if r[0] == "connection"][0]
        self.assertEqual(row[1], "failed")
        self.assertIn("IPv4 address as server.host", row[2])

    def test_a_worker_that_keeps_ipv6_is_not_asked_for_anything_again(self):
        asked = []
        inst = self.installer(given={"network.ipv6": "enabled"}, resolve4=lambda host, port: asked.append(host) or "192.0.2.50")
        inst.run_all()
        self.assertEqual(asked, [])

    def test_the_server_phase_has_one_heading_printed_before_its_output_not_a_second_one_after_it(self):
        """Seen on a real install: 'The server' at the start and 'Setting up the server' printed late, after the server's own output."""
        self.installer(given={"transport.kind": "direct"}).run_all()
        headings = [line for line in self.said if "The server" in line or "Setting up the server" in line]
        self.assertEqual(len([h for h in headings if "Setting up the server" in h]), 0, headings)
        self.assertEqual(len([h for h in headings if h.strip().endswith("The server")]), 1, headings)

    def failed_clone(self, sudo_without_password, ask=None, tty=False):
        class Dead(Exception):
            why = "fatal: detected dubious ownership"
            steps = ["the cause-specific step"]
        self.repos.clone_all = lambda home: (_ for _ in ()).throw(Dead("clone failed"))
        real = self.ssh.capture
        self.ssh.capture = lambda remote, timeout=None: subprocess.CompletedProcess(remote, 0 if sudo_without_password else 1, "", "") if remote.startswith("sudo -n systemctl disable") else real(remote)
        with mock.patch.object(sys.stdin, "isatty", return_value=tty):
            with self.assertRaises(install.SetupError) as e:
                inst = self.installer(given={"transport.kind": "direct"})
                inst.ask = ask
                inst.run_all()
        return e.exception

    def test_a_worker_whose_sudo_wants_a_password_is_stopped_only_after_asking_the_person(self):
        """sudo remembers a password per terminal, so the setup's own cannot be reused for a second connection: the person is asked, and a yes runs the stop with a terminal."""
        asked = []
        e = self.failed_clone(False, ask=lambda prompt: asked.append(prompt) or "y", tty=True)
        self.assertEqual(len(asked), 1)
        self.assertIn("Stop it now?", asked[0])
        self.assertTrue([c for c in getattr(self.ssh, "interactive_calls", []) if "sudo systemctl disable --now" in c and "fetch.timer" in c])
        self.assertTrue(any("job loop was stopped" in step for step in e.steps))

    def test_a_no_leaves_the_loop_running_and_says_the_one_command_in_code_style(self):
        e = self.failed_clone(False, ask=lambda prompt: "n", tty=True)
        self.assertEqual(getattr(self.ssh, "interactive_calls", []), [])
        text = " ".join(e.steps)
        self.assertIn("may still be running", text)
        self.assertRegex(text, r"`ssh -t admin" + "@" + r"worker.example 'sudo systemctl disable --now [^`]*fetch.timer[^`]*'`")          # a single backtick span: shown as code

    def test_without_a_terminal_nothing_is_asked_and_the_command_is_given(self):
        e = self.failed_clone(False, ask=None, tty=False)
        self.assertEqual(getattr(self.ssh, "interactive_calls", []), [])
        self.assertIn("may still be running", " ".join(e.steps))

    def test_an_install_already_on_the_server_keeps_its_worker_account_even_when_the_saved_answers_do_not_say(self):
        self.ssh.files["/etc/armada/armada.toml"] = '[server]\nadmin_user = "me"\nworker_user = "cwworker"\n'
        inst = self.installer()
        inst.run_all()
        self.assertEqual(inst.cfg.server.worker_user, "cwworker")
        self.assertIn(b"cwworker", b"".join(d for _, d in self.ssh.sent))                          # and the answers sent to the server say so

    def test_an_explicit_worker_account_answer_beats_the_one_on_the_server(self):
        self.ssh.files["/etc/armada/armada.toml"] = '[server]\nworker_user = "cwworker"\n'
        inst = self.installer(given={"server.worker_user": "other"})
        inst.run_all()
        self.assertEqual(inst.cfg.server.worker_user, "other")

    def test_a_key_that_is_already_on_github_is_not_added_twice(self):
        self.machine.replies["gh repo deploy-key list -R someone/armada-queue"] = Result(0, json.dumps([{"key": QUEUE_PUB.rsplit(" ", 1)[0], "title": "old", "readOnly": True}]))
        self.installer().run_all()
        adds = self.ran_local("gh repo deploy-key add")
        self.assertEqual(len(adds), 1)
        self.assertIn("someone/armada-results", adds[0])
        present = [line for line in self.said if "PRESENT" in line]
        self.assertEqual(len(present), 1, present)                                     # said once, at the end: while the server prints, a line from here would land in the middle of its own
        self.assertIn("someone/armada-queue", present[0])
        self.assertIn("read-only", present[0])

    def test_the_answers_sent_to_the_server_are_complete_and_valid(self):
        self.installer().run_all()
        text = dict(self.ssh.sent)[f"cat > {REMOTE}/answers.toml"].decode()
        import tomllib
        data = tomllib.loads(text)
        clean, problems = config.validate(data)
        self.assertEqual(problems, [])
        self.assertEqual(data["github"]["owner"], "someone")
        self.assertIn("lan_deny_out", data["network"])               # an answer equal to its default is still written
        self.assertIn("worker_user", data["server"])
        self.assertEqual(clean["server"]["admin_user"], "admin")

    def test_the_servers_own_facts_become_the_suggestions(self):
        ssh = FakeSsh()
        ssh.files["/proc/meminfo"] = "MemTotal:        2000000 kB\n"        # about 2 GB
        inst = self.installer(ssh=ssh)
        inst.run_all()
        text = dict(ssh.sent)[f"cat > {REMOTE}/answers.toml"].decode()
        self.assertIn('profile = "old-laptop"', text)

    def test_everything_is_asked_once_here_and_nothing_is_asked_on_the_server(self):
        self.installer().run_all()
        self.assertEqual(len(self.ssh.popen_calls), 1)
        self.assertNotIn("--yes", self.ssh.popen_calls[0][0])


class FirstJobRetries(unittest.TestCase):
    """The first job is tried again only while the worker is still starting, never after it gave a real answer."""

    def run_verify(self, outcomes):
        """outcomes: one (exit code, LAST_RESULT) per attempt."""
        from armada.client import cli as client_cli
        from armada.admin import cli as admin_cli
        script, said, calls = list(outcomes), [], []

        def fake_main(argv):
            calls.append(argv)
            rc, last = script.pop(0)
            client_cli.LAST_RESULT.clear()
            client_cli.LAST_RESULT.update(last)
            return rc
        saved = (client_cli.main, admin_cli.main)
        admin_calls = self.admin_calls = []
        client_cli.main, admin_cli.main = fake_main, lambda argv: admin_calls.append(argv) or 0
        try:
            ok = install.default_verify(cfg_of(), say=said.append, sleep=lambda s: None, attempts=8)
        finally:
            client_cli.main, admin_cli.main = saved
        return ok, len(calls), said

    def test_the_final_check_is_about_this_worker_only_not_every_worker_you_have(self):
        """Seen on a real install of a third worker: the check that closes the install also went and checked the other two."""
        ok, tries, said = self.run_verify([(0, {})])
        self.assertTrue(ok)
        self.assertEqual(self.admin_calls, [["check", "--worker", cfg_of().identity.name]])

    def test_a_worker_that_is_locked_is_not_retried(self):
        ok, tries, said = self.run_verify([(3, {"locked": True})] * 8)
        self.assertEqual((ok, tries), (False, 1))
        self.assertTrue(any("Not trying again" in s and "locked" in s for s in said))

    def test_a_job_that_ran_and_failed_is_not_retried(self):
        ok, tries, said = self.run_verify([(1, {"status": "error", "note": "boom"})] * 8)
        self.assertEqual((ok, tries), (False, 1))
        self.assertTrue(any("status error" in s for s in said))

    def test_no_answer_yet_is_retried_until_it_works(self):
        ok, tries, said = self.run_verify([(1, {}), (1, {}), (0, {"status": "ok"})])
        self.assertEqual((ok, tries), (True, 3))
        self.assertEqual(sum("still starting" in s for s in said), 2)


class ApproverKeyDelivery(InstallBase):
    def test_the_public_key_goes_to_the_server_and_the_command_says_where(self):
        pub = "ssh-" + "ed25519 " + "AAAAC3NzaC1lZDI1NTE5AAAAI" + "PUBLICKEY" * 4 + " arm-approval"
        (self.tmp / "client-home" / "approval").mkdir(parents=True)
        self.machine.put(str(self.tmp / "client-home" / "approval" / "key.pub"), pub + "\n")
        inst = self.installer()
        inst.ssh = self.ssh
        d, rev = inst.deliver({"server": {"admin_user": "admin"}})
        self.assertEqual(dict(self.ssh.sent)[f"cat > {d}/approver.pub"], (pub + "\n").encode())
        inst.cfg = config.Config(config.validate({"server": {"host": "worker.example", "admin_user": "admin"}})[0])
        inst.server_half(d, rev)
        self.assertIn(f"--approver-file {d}/approver.pub", self.ssh.popen_calls[-1][0])

    def test_without_a_key_nothing_is_sent(self):
        inst = self.installer()
        inst.ssh = self.ssh
        d, rev = inst.deliver({"server": {"admin_user": "admin"}})
        self.assertFalse(any("approver.pub" in remote for remote, _ in self.ssh.sent))


class Rerun(InstallBase):
    """Running install again after a stopped run: earlier answers are the defaults, and a finished server setup is not repeated."""

    def finished_server_but_not_the_job(self, ok_job=False):
        first = self.installer(verify=lambda cfg: ok_job)
        first.run_all()
        return first

    def test_a_stopped_first_job_is_resumed_without_the_questions_or_the_server(self):
        self.finished_server_but_not_the_job()
        popens, asked = len(self.ssh.popen_calls), []
        again = self.installer(given={}, ask=lambda q: asked.append(q) or "")
        again.run_all()
        self.assertEqual(len(self.ssh.popen_calls), popens, "the server setup was not run again")
        self.assertEqual(self.verified, ["someone"])
        self.assertTrue(any("did not finish the first job" in line for line in self.said))
        self.assertIn("job", again.progress())

    def test_a_finished_install_is_not_resumed(self):
        self.finished_server_but_not_the_job(ok_job=True)
        self.assertFalse(self.installer().resumable())

    def test_a_changed_release_is_installed_again(self):
        self.finished_server_but_not_the_job()
        changed = self.installer(archive=lambda src: (b"TARDATA", "b" * 40, False))
        self.assertFalse(changed.resumable())

    def test_a_preview_never_records_progress(self):
        inst = self.installer(dry_run=True)
        inst.run_all()
        self.assertEqual(inst.progress(), {})

    def test_the_servers_answers_are_remembered_too_but_not_secrets(self):
        inst = self.installer(given={"hardware.profile": "workstation", "network.ipv6": "disabled", "alerts.kind": "ntfy", "alerts.url": "https://ntfy.example/private-topic"})
        inst.run_all()
        prev = self.installer(given={}).previous_answers()
        self.assertEqual((prev["hardware.profile"], prev["network.ipv6"], prev["alerts.kind"]), ("workstation", "disabled", "ntfy"))
        self.assertNotIn("alerts.url", prev)
        self.assertNotIn("private-topic", self.machine.read(inst.answers_file()))

    def test_the_earlier_answers_are_the_defaults(self):
        self.finished_server_but_not_the_job()
        again = self.installer(given={})
        self.assertEqual(again.previous_answers()["server.host"], "worker.example")
        self.assertEqual(again.previous_answers()["github.owner"], "someone")


class WithTheScreen(InstallBase):
    def installer_with_screen(self, events):
        from test_tui import prompter
        ui, term = prompter(events)
        inst = install.Installer(self.tmp, ssh_factory=lambda h, u, p: self.ssh, local=self.machine, say=self.said.append, given={}, use_defaults=False, ask=None, ui=ui,
                                 repos_factory=lambda cfg: self.repos, poll_s=1, sleep=lambda s: None, verify=lambda cfg: True, home=self.tmp / "client-home",
                                 archive=lambda src: (b"TARDATA", "a" * 40, False))
        return inst, term

    def test_the_questions_use_the_screen_and_the_facts_wait_until_they_are_done(self):
        from test_tui import typed
        from armada.setup import questions
        total = questions.count_to_ask(("client", "server"), {})
        self.assertEqual(total, 7)                                   # the server, your account on it, the connection method, GitHub, the machine, what the computer is used for, alerts: everything else has a safe default (IPv6 is asked with --advanced)
        events = typed("worker.example", "admin") + typed("", "someone", "", "", "", "") + ["enter"]       # the connection questions, the rest (Enter on the connection method first), then Enter on the review
        inst, term = self.installer_with_screen(events)
        inst.run_all()
        screen = term.screen.text()
        self.assertIn("@armada", screen)
        self.assertIn(f"{total} of {total} done", screen)
        for label, value in (("Server address", "worker.example"), ("Admin account", "admin"), ("GitHub account", "someone")):
            self.assertRegex(screen, rf"✓ {label}\s+{value}")
        self.assertEqual(len([ln for ln in screen.splitlines() if "✓" in ln]), total)
        said = "\n".join(self.said)
        self.assertIn("operating system", said.lower())
        self.assertIn("connected to the server", said)
        self.assertEqual(len(self.ssh.popen_calls), 1)

    def test_the_defaults_land_in_the_answers_sent_to_the_server(self):
        from test_tui import typed
        events = typed("worker.example", "admin") + typed("", "someone", "", "", "", "") + ["enter"]
        inst, _ = self.installer_with_screen(events)
        inst.run_all()
        import tomllib
        data = tomllib.loads(dict(self.ssh.sent)[f"cat > {REMOTE}/answers.toml"].decode())
        clean, problems = config.validate(data)
        self.assertEqual(problems, [])
        self.assertEqual(clean["server"]["ssh_port"], 22)                              # not asked, so the default
        self.assertEqual(clean["github"]["queue_repo"], "armada-queue")          # derived from the install name

    def test_stepping_back_from_the_first_other_question_returns_to_the_connection_questions(self):
        from test_tui import typed
        events = typed("worker.example", "admin") + ["up"] + ["enter", "enter"] + typed("", "someone", "", "", "", "") + ["enter"]
        inst, term = self.installer_with_screen(events)
        inst.run_all()
        self.assertEqual(len([c for c in self.ssh.calls if c == "true"]), 2)            # it connected again after the person went back
        self.assertEqual(len(self.ssh.popen_calls), 1)

    def test_advanced_settings_are_asked_only_when_asked_for(self):
        from test_tui import typed
        from armada.setup import questions
        every = questions.count_to_ask(("client", "server"), {}, advanced=True)
        self.assertGreater(every, 15)
        inst, term = self.installer_with_screen(typed("worker.example", "admin", "2222") + typed("", "someone") + typed(*[""] * (every - 5)) + ["enter"])
        inst.advanced = True
        inst.run_all()
        self.assertIn("SSH port", term.screen.text())

    def test_without_a_terminal_nothing_changes_in_what_is_printed(self):
        self.installer().run_all()
        said = self.said
        self.assertLess([i for i, line in enumerate(said) if "Connecting to the server" in line][0], [i for i, line in enumerate(said) if "operating system" in line.lower()][0])


class Failures(InstallBase):
    def test_an_unsupported_server_is_refused_before_anything_changes(self):
        ssh = FakeSsh(os_release="ID=fedora\nVERSION_ID=40\n")
        with self.assertRaises(SetupError) as e:
            self.installer(ssh=ssh).run_all()
        self.assertIn("not supported", e.exception.why)
        self.assertFalse(self.machine.exists(self.machine.env["HOME"] + "/.config/armada/armada.toml"))
        self.assertEqual(ssh.sent, [])
        self.assertEqual(self.ran_local("gh"), [])

    def test_a_server_that_cannot_be_logged_into_says_how_to_fix_it(self):
        with self.assertRaises(SetupError) as e:
            self.installer(ssh=FakeSsh(connect=False)).run_all()
        self.assertIn("ssh-copy-id admin" + "@" + "worker.example", " ".join(e.exception.steps))
        self.assertFalse(self.machine.exists(self.machine.env["HOME"] + "/.config/armada/armada.toml"))

    def test_missing_connection_answers_are_named(self):
        inst = install.Installer(self.tmp, ssh_factory=lambda *a: self.ssh, local=self.machine, say=self.said.append, given={}, use_defaults=True)
        with self.assertRaises(SetupError) as e:
            inst.run_all()
        self.assertIn("server.host", e.exception.why)

    def test_the_server_waiting_for_keys_is_reported_and_the_folder_still_removed(self):
        ssh = FakeSsh(rc=EXIT_WAITING)
        with self.assertRaises(SetupError) as e:
            self.installer(ssh=ssh).run_all()
        self.assertIn("still waiting for its deploy keys", e.exception.args[0])
        self.assertIn(f"rm -rf {REMOTE}", ssh.calls)
        self.assertEqual(self.verified, [])

    def test_a_session_the_worker_stopped_answering_says_so_not_just_an_exit_code(self):
        ssh = FakeSsh(rc=255)                                                  # ssh's own code: keep-alives got no reply (a firewall switched on mid-install, a cut link)
        with self.assertRaises(SetupError) as e:
            self.installer(ssh=ssh).run_all()
        self.assertIn("connection to the worker was lost", e.exception.args[0])
        self.assertIn("firewall", e.exception.why)
        self.assertIn(("Exit code", "255"), e.exception.facts)
        self.assertIn(f"rm -rf {REMOTE}", ssh.calls)

    def test_a_poll_that_times_out_stops_the_server_half_instead_of_leaving_it_running(self):
        ssh = FakeSsh(rc=0)
        real = ssh.capture

        def stalls(remote, timeout=None):
            if remote.startswith("test -e") and timeout:
                raise ClientError("Could not connect", "no answer from worker.example in 60 seconds")
            return real(remote, timeout)
        ssh.capture = stalls
        with self.assertRaises(ClientError):
            self.installer(ssh=ssh).run_all()
        self.assertEqual(ssh.procs[0].stopped[:2], ["terminate", "wait"])

    def test_a_normal_run_never_stops_the_server_half_early(self):
        ssh = FakeSsh(rc=0)
        self.installer(ssh=ssh).run_all()
        self.assertEqual(ssh.procs[0].stopped, [])

    def test_a_failed_server_run_stops_and_cleans_up(self):
        ssh = FakeSsh(rc=3)
        with self.assertRaises(SetupError) as e:
            self.installer(ssh=ssh).run_all()
        self.assertIn(("Exit code", "3"), e.exception.facts)                                 # (a fixed title; the exit code is a labelled row)
        self.assertIn(f"rm -rf {REMOTE}", ssh.calls)
        self.assertEqual(self.verified, [])

    def test_an_odd_working_folder_name_is_never_used_or_removed(self):
        ssh = FakeSsh()
        orig = ssh.capture
        ssh.capture = lambda remote, timeout=None: subprocess.CompletedProcess(remote, 0, "/etc\n", "") if "mktemp" in remote else orig(remote)
        with self.assertRaises(SetupError):
            self.installer(ssh=ssh).run_all()
        self.assertFalse([c for c in ssh.calls if c.startswith("rm -rf")])
        self.assertEqual(ssh.sent, [])


class WithoutGh(InstallBase):
    def test_the_manual_steps_are_shown_with_the_keys_and_the_right_access(self):
        self.machine.env["TOOLS"] = "git ssh"
        self.installer().run_all()
        self.assertEqual(self.ran_local("gh "), [])
        text = "\n".join(self.said)
        self.assertIn("https://github.com/someone/armada-queue/settings/keys", text)
        self.assertIn("leave write access OFF", text)
        self.assertIn("https://github.com/someone/armada-results/settings/keys", text)
        self.assertIn("'Allow write access' ticked", text)
        self.assertIn(QUEUE_PUB, text)
        self.assertEqual(text.count("gh` is not available"), 1)


class Preview(InstallBase):
    def test_a_preview_creates_nothing_and_asks_for_no_password(self):
        inst = self.installer(dry_run=True)
        inst.run_all()
        self.assertEqual(self.ssh.popen_calls, [])
        self.assertEqual(self.ran_local("gh repo create"), [])
        self.assertEqual(self.ran_local("gh repo deploy-key add"), [])
        self.assertFalse(self.machine.exists(self.machine.env["HOME"] + "/.config/armada/armada.toml"))
        previews = [c for c in self.ssh.calls if c.startswith("env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=")]
        self.assertEqual(len(previews), 1)
        self.assertNotIn("sudo", previews[0])
        self.assertNotIn("--apply", previews[0])
        self.assertIn("PREVIEW OUTPUT", "\n".join(self.said))
        self.assertIn(f"rm -rf {REMOTE}", self.ssh.calls)
        self.assertEqual(self.verified, [])


class Packaging(unittest.TestCase):
    def test_a_git_checkout_is_sent_as_its_committed_files_only(self):
        d = Path(tempfile.mkdtemp())
        sh("git", "init", "-q", "-b", "main", str(d))
        (d / "src").mkdir()
        (d / "src" / "a.py").write_text("a = 1\n")
        sh("git", "add", "-A", cwd=d)
        sh("git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "x", cwd=d)
        (d / "src" / "a.py").write_text("a = 2\n")                         # an uncommitted change
        (d / "secret.txt").write_text("untracked\n")
        data, rev, dirty = install.archive_source(d)
        import io
        import tarfile
        names = tarfile.open(fileobj=io.BytesIO(data)).getnames()
        self.assertIn("src/a.py", names)
        self.assertNotIn("secret.txt", names)
        self.assertFalse([n for n in names if n.startswith(".git")])
        self.assertEqual(len(rev), 40)
        self.assertTrue(dirty)
        self.assertEqual(tarfile.open(fileobj=io.BytesIO(data)).extractfile("src/a.py").read(), b"a = 1\n")      # the committed content, not the edit

    def test_a_plain_folder_is_identified_by_its_contents(self):
        d = Path(tempfile.mkdtemp())
        (d / "src").mkdir()
        (d / "src" / "a.py").write_text("a = 1\n")
        (d / "src" / "__pycache__").mkdir()
        (d / "src" / "__pycache__" / "x.pyc").write_bytes(b"x")
        data, rev, dirty = install.archive_source(d)
        import io
        import tarfile
        self.assertEqual(tarfile.open(fileobj=io.BytesIO(data)).getnames(), ["src", "src/a.py"])
        self.assertRegex(rev, r"^[0-9a-f]{40}$")
        self.assertFalse(dirty)

    def test_toml_full_writes_every_answer(self):
        text = toml_out.dump({"network": {"lan_deny_out": True, "ipv6": "enabled"}}, full=True)
        self.assertIn("lan_deny_out = true", text)
        self.assertIn('ipv6 = "enabled"', text)
        self.assertNotIn("lan_deny_out", toml_out.dump({"network": {"lan_deny_out": True}}))


class DeployKeyUnits(unittest.TestCase):
    def cfg(self):
        return config.Config(config.validate({"github": {"owner": "someone"}, "server": {"admin_user": "admin"}})[0])

    def test_a_failed_add_reports_the_reason_and_is_retried_next_time(self):
        calls = []

        def run(argv):
            calls.append(argv)
            if argv[3] == "list":
                return Result(0, "[]")
            return Result(1, "HTTP 403: Resource not accessible by personal access token")
        dk = keys.DeployKeys(self.cfg(), run, lambda n: "/usr/bin/gh")
        out = dk.sync({"queue": QUEUE_PUB})
        self.assertIn("HTTP 403", out[0][1])
        self.assertNotIn("queue", dk.done)
        dk.sync({"queue": QUEUE_PUB})
        self.assertEqual(len([c for c in calls if c[3] == "add"]), 2)

    def test_a_results_key_that_is_read_only_on_github_is_replaced_with_one_that_can_write(self):
        calls = []
        listing = json.dumps([{"id": 9, "key": RESULTS_PUB.rsplit(" ", 1)[0], "title": "x", "read_only": True}])        # the name this gh really prints

        def run(argv):
            calls.append(argv)
            return Result(0, listing if argv[3] == "list" else "")
        dk = keys.DeployKeys(self.cfg(), run, lambda n: "/usr/bin/gh")
        self.assertEqual(dk.sync({"results": RESULTS_PUB}), [("results", "fixed")])
        self.assertTrue(any(c[3] == "delete" and "9" in c for c in calls))
        self.assertTrue(any(c[3] == "add" and "--allow-write" in c for c in calls))
        calls.clear()
        dk2 = keys.DeployKeys(self.cfg(), run, lambda n: "/usr/bin/gh")
        self.assertEqual(dk2.sync({"queue": RESULTS_PUB}), [("queue", "present")])               # a read-only queue key is correct: left alone
        self.assertFalse([c for c in calls if c[3] in ("delete", "add")])

    def test_when_github_does_not_answer_the_key_check_nothing_is_added_blindly(self):
        calls = []

        def run(argv):
            calls.append(argv)
            return Result(1, 'Get "https://api.github.com/repos/x/keys": net/http: TLS handshake timeout')
        dk = keys.DeployKeys(self.cfg(), run, lambda n: "/usr/bin/gh")
        (which, status), = dk.sync({"results": RESULTS_PUB})
        self.assertIn("TLS handshake timeout", status)
        self.assertIn("run arm-setup install again", status)
        self.assertFalse([c for c in calls if c[3] == "add"])
        self.assertNotIn("results", dk.done)

    def test_a_key_left_by_a_replaced_account_is_reported_with_its_removal_command_and_never_removed(self):
        notes, calls = [], []
        listing = json.dumps([{"id": 1, "key": QUEUE_PUB.rsplit(" ", 1)[0], "title": "armada-server", "read_only": True},
                              {"id": 2, "key": "ssh-ed25519 AAAAOLDACCOUNT", "title": "armada-server", "read_only": True},
                              {"id": 3, "key": "ssh-ed25519 AAAAELSE", "title": "someone-elses-key", "read_only": True}])

        def run(argv):
            calls.append(argv)
            return Result(0, listing)
        dk = keys.DeployKeys(self.cfg(), run, lambda n: "/usr/bin/gh", note=lambda *a: notes.append(a))
        dk.sync({"queue": QUEUE_PUB})
        stale = [n for n in notes if "stale" in n[0]]
        self.assertEqual(len(stale), 1)
        self.assertIn("gh repo deploy-key delete 2 -R someone/armada-queue", stale[0][2])
        self.assertFalse([c for c in calls if c[3] == "delete"])

    def test_published_reads_only_real_public_keys(self):
        ssh = FakeSsh()
        ssh.files["/etc/armada/deploy-keys/queue.pub"] = "ssh-ed25519 AAA c\n"
        ssh.files["/etc/armada/deploy-keys/results.pub"] = "not a key\n"
        self.assertEqual(keys.published(ssh, "/etc/armada"), {"queue": "ssh-ed25519 AAA c"})

    def test_complete_needs_both_keys(self):
        dk = keys.DeployKeys(self.cfg(), lambda a: Result(0, "[]"), lambda n: "gh")
        dk.sync({"queue": QUEUE_PUB})
        self.assertFalse(dk.complete)
        dk.sync({"results": RESULTS_PUB})
        self.assertTrue(dk.complete)


class Command(InstallBase):
    def test_the_install_command_runs_through_the_cli_and_a_preview_says_so(self):
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = setup_cli.main(["install", "--dry-run", "--yes", "--source", str(self.tmp), "--set", "server.host=worker.example", "--set", "server.admin_user=admin",
                                   "--set", "github.owner=someone"], host=self.machine, repos_factory=lambda cfg: self.repos, ssh_factory=lambda h, u, p: self.ssh)
        self.assertEqual(code, 0)
        self.assertIn("Nothing was changed on the server", err.getvalue())

    def test_help_lists_install(self):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            setup_cli.main(["help"])
        self.assertIn("install", out.getvalue())


class TheCheckoutIsTheReleaseTheOthersGet(unittest.TestCase):
    """The step where the workers diverged: arm-setup installs the checkout's HEAD, arm-admin apply installs only published commits. Said before anything is sent."""

    def run_notice(self, rev, tip, has_tip=True, rev_in_tip=False):
        def run(argv, **kw):
            if argv[:2] == ["git", "ls-remote"]:
                return subprocess.CompletedProcess(argv, 0, f"{tip}\trefs/heads/main\n" if tip else "", "")
            if "cat-file" in argv:
                return subprocess.CompletedProcess(argv, 0 if has_tip else 1, b"", b"")
            return subprocess.CompletedProcess(argv, 0 if rev_in_tip else 1, b"", b"")                      # merge-base --is-ancestor
        return install.release_notice("/checkout", rev, "https://example.invalid/p.git", run=run)

    def test_the_published_release_says_nothing(self):
        self.assertIsNone(self.run_notice("a" * 40, "a" * 40))

    def test_no_network_says_nothing(self):
        self.assertIsNone(self.run_notice("a" * 40, ""))

    def test_a_checkout_older_than_the_published_release_is_called_older(self):
        kind, rows, why, steps = self.run_notice("a" * 40, "b" * 40, rev_in_tip=True)
        self.assertEqual(kind, "older")
        self.assertIn("behind", why)

    def test_a_commit_that_is_not_on_the_release_branch_is_called_unpublished_and_the_fix_is_named(self):
        kind, rows, why, steps = self.run_notice("a" * 40, "b" * 40)
        self.assertEqual(kind, "unpublished")
        self.assertIn("arm-admin apply cannot compare", why)
        self.assertTrue(any("arm-admin apply --force" in s for s in steps))

    def test_deliver_says_so_before_it_sends_anything(self):
        said = []
        ssh = mock.Mock()
        ssh.capture.return_value = subprocess.CompletedProcess([], 0, "/tmp/arm-install.abc123\n", "")
        ssh.send.return_value = subprocess.CompletedProcess([], 0, b"", b"")
        with mock.patch.object(install, "release_notice", return_value=("unpublished", [("This checkout", "aaaaaaaaa")], "why", ["step"])), \
                mock.patch.object(install.ui_mod, "say", side_effect=lambda *a, **k: said.append(a[0])):
            install.deliver_source(ssh, "/x", archive=lambda s: (b"tar", "a" * 40, False), published="https://example.invalid/p.git")
        self.assertEqual(said, ["This is not the release the other workers get"])
        self.assertTrue(ssh.send.called)                                                          # said, and then carried on: a test machine may want exactly this




if __name__ == "__main__":
    unittest.main()
