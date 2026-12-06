"""A lockdown the worker account cannot clear: the root helper's record, the signed unlock, root's unlock, and the upgrade."""
import json
import os
import socket
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402,F401
from armada import alerts, approvals, guard, helper, privileged, update  # noqa: E402
from test_helper import HelperFixture, WORKER_UID  # noqa: E402

SINCE = "2026-11-17T00:00:00Z"


class Fixture(HelperFixture):
    def setUp(self):
        super().setUp()
        self.state = Path(self.cfg.path("state"))
        self.state.mkdir(parents=True)
        self.down = False
        self.lock = alerts.Lockdown(self.state, alerts.Notifier(syslog=False), guard.SecurityLog(self.state / "security.log"),
                                    root_file=helper.lock_file(self.cfg), ask=self.ask)

    def ask(self, request):
        if self.down:
            return {"status": "error", "note": "the root helper could not be reached (test)"}
        return helper.handle(json.dumps(request), self.cfg, WORKER_UID, now=lambda: self.now, worker_uid=WORKER_UID, log=self.logged.append)

    def order(self, key="key", action="unlock", lock=None, **kw):
        record = approvals.make_control_record(action, lock=lock or self.lock.locked()["since"], now=self.now, **kw)
        return approvals.bundle(record, approvals.sign(record, self.d / key, namespace=approvals.CONTROL_NAMESPACE))

    def engage(self):
        self.lock.engage("breach", "j-1", {"canary_access"})

    def log_kinds(self):
        return [json.loads(line)["kind"] for line in (self.state / "security.log").read_text().splitlines()]


class Held(Fixture):
    def test_deleting_the_workers_file_leaves_it_locked_and_is_logged_once(self):
        self.engage()
        self.lock.file.unlink()
        self.assertTrue(self.lock.locked()["tampered"])
        self.lock.remind_if_due()
        self.lock.remind_if_due()
        self.assertEqual(self.log_kinds().count("tamper"), 1)

    def test_without_a_signed_order_nothing_is_cleared(self):
        self.engage()
        for order in (None, "{}", self.order(key="stranger"), self.order(lock="1999-01-01T00:00:00Z"), self.order(action="cancel", job="j-1")):
            with self.assertRaises(alerts.LockHeld):
                self.lock.clear(order=order)
        self.assertTrue(self.lock.file.exists() and helper.lock_file(self.cfg).exists())

    def test_a_signed_order_clears_both(self):
        self.engage()
        self.assertTrue(self.lock.clear(order=self.order()))
        self.assertIsNone(self.lock.locked())
        self.assertFalse(helper.lock_file(self.cfg).exists())

    def test_the_record_carries_the_helpers_own_time(self):
        self.ask({"op": "lock", "record": {"since": SINCE}})
        self.assertNotEqual(self.lock.held()["since"], SINCE)
        answer = self.ask({"op": "unlock", "order": self.order(lock=SINCE)})
        self.assertEqual(answer["status"], "refused")
        self.assertTrue(helper.lock_file(self.cfg).exists())

    def test_an_order_is_good_for_one_unlock_even_within_the_same_second(self):
        with mock.patch.object(helper, "iso", return_value=SINCE):
            self.engage()
            order = self.order(lock=SINCE)
            helper.release(self.cfg, "root")
            self.engage()
        answer = self.ask({"op": "unlock", "order": order})
        self.assertIn("already unlocked", answer["note"])
        self.assertTrue(helper.lock_file(self.cfg).exists())

    def test_a_deeply_nested_lock_file_still_means_locked(self):
        self.lock.file.write_text("[")
        with mock.patch.object(alerts.json, "loads", side_effect=RecursionError):     # what Python 3.11 does with "[" * 60000
            self.assertEqual(self.lock.locked()["reason"], "unreadable lockdown file")

    def test_a_helper_that_was_away_gets_the_record_on_a_later_pass(self):
        self.down = True
        self.engage()
        self.assertIn("could not be reached", self.lock.locked()["unsecured"])
        self.down = False
        self.lock.remind_if_due()
        self.assertTrue(helper.lock_file(self.cfg).exists())
        self.assertNotIn("unsecured", self.lock.locked())

    def test_a_half_finished_unlock_stays_locked_is_not_held_again_and_can_be_retried(self):
        self.engage()
        order = self.order()
        helper.release(self.cfg, "test")                       # the helper removed its record, the worker stopped before removing its own
        self.lock.remind_if_due()
        self.assertTrue(self.lock.locked())
        self.assertFalse(helper.lock_file(self.cfg).exists())
        self.assertTrue(self.lock.clear(order=order))

    def test_hostile_requests_are_bounded_and_a_repeat_writes_nothing(self):
        for bad in ({"op": "lock", "record": "x"}, {"op": "lock", "record": {"detail": "a" * 100000}}, {"op": "x"}, {"op": ["lock"]}):
            self.ask(bad)
        self.assertLess(helper.lock_file(self.cfg).stat().st_size, 2000)
        self.assertEqual(len((helper.state_dir(self.cfg) / "lockdown.log").read_text().splitlines()), 1)
        self.assertEqual(helper.handle('{"op": "lock"}', self.cfg, WORKER_UID + 1, worker_uid=WORKER_UID)["status"], "refused")

    @unittest.skipIf(os.geteuid() == 0, "root can enter any folder")
    def test_a_folder_from_an_earlier_release_the_worker_cannot_enter_holds_no_record(self):
        folder = helper.state_dir(self.cfg)
        folder.mkdir()
        os.chmod(folder, 0)
        self.addCleanup(os.chmod, folder, 0o700)
        self.assertIsNone(self.lock.locked())


class RootUnlock(Fixture):
    def test_root_removes_the_record_and_then_the_worker_clears_its_own_file(self):
        self.engage()
        ran = []

        def run(argv):
            ran.append((argv[:3], argv[-1], helper.lock_file(self.cfg).exists()))
            self.lock.clear()
            return type("R", (), {"returncode": 0})()
        self.assertEqual(update.root_unlock(self.cfg, run=run), 0)
        self.assertEqual(ran, [(["runuser", "-u", self.cfg.server.worker_user], "unlock", False)])
        self.assertIsNone(self.lock.locked())


class Upgrade(Fixture):
    def sync(self):
        return update.sync_helper_socket(self.cfg, systemctl=lambda *a: None)

    def test_an_existing_lockdown_is_carried_over_once(self):
        self.lock.file.write_text(json.dumps({"kind": "breach", "since": SINCE}))
        self.assertEqual(self.sync(), "started")
        self.assertEqual(self.lock.held()["kind"], "breach")
        self.assertEqual(os.stat(helper.state_dir(self.cfg)).st_mode & 0o777, 0o711)
        helper.release(self.cfg, "test")
        self.sync()
        self.assertIsNone(self.lock.held())

    def test_a_deeply_nested_file_still_gets_a_record(self):
        self.lock.file.write_text("[")
        with mock.patch.object(update.json, "loads", side_effect=RecursionError):     # what Python 3.11 does with "[" * 60000
            self.assertEqual(self.sync(), "started")
        self.assertIn("could not be read", self.lock.held()["reason"])

    def test_a_link_or_a_folder_in_its_place_still_locks_and_is_not_followed(self):
        secret = self.d / "secret"
        secret.write_text('{"detail": "not yours"}')
        self.lock.file.symlink_to(secret)
        self.sync()
        self.assertNotIn("detail", self.lock.held())
        self.assertIn("could not be read", self.lock.held()["reason"])

    def test_missing_lock_units_are_written_from_the_installed_release(self):
        prefix = str(self.d / "root")
        etc = update._dest(prefix, "/etc/systemd/system")
        etc.mkdir(parents=True, exist_ok=True)
        update._dest(prefix, self.cfg.path("source_clone")).mkdir(parents=True)
        mark = update._dest(prefix, self.cfg.path("installed_rev"))
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text("abc1234\n")
        templates = Path(__file__).resolve().parents[1] / "templates" / "systemd"
        calls = []

        def git(argv):
            return 0, (templates / argv[-1].rsplit("/", 1)[1]).read_text()
        for _ in range(2):                                    # the second time there is nothing to write
            update.add_lock_units(self.cfg, systemctl=lambda *a: calls.append(a), prefix=prefix, run=git)
        self.assertEqual(calls, [("daemon-reload",)])
        self.assertIn("--locks", (etc / self.cfg.unit("helper-lock.service")).read_text())
        started = []
        update.sync_helper_socket(self.cfg, systemctl=lambda *a: started.append(a[-1]), prefix=prefix)
        self.assertEqual(started, [self.cfg.unit("helper.socket"), self.cfg.unit("helper-lock.socket")])


@unittest.skipUnless(hasattr(socket, "AF_UNIX"), "unix sockets")
class Datagrams(Fixture):
    def serve(self, *messages):
        here, there = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        with here, there:
            for m in messages:
                here.send(m)
            helper.serve_locks(there, self.cfg, idle_s=0.2)

    def test_a_request_is_held_and_a_repeat_writes_nothing(self):
        self.serve(b'{"kind": "breach"}', b'{"kind": "quarantine"}')
        self.assertEqual(self.lock.held()["kind"], "breach")
        self.assertEqual(len((helper.state_dir(self.cfg) / "lockdown.log").read_text().splitlines()), 1)

    def test_a_request_that_cannot_be_read_still_locks(self):
        for bad in (b"zzz", b"\xff", b"[" * 60000 if sys.platform == "linux" else b"[", b'{"detail": "' + b"a" * 1000):
            self.serve(bad)
            self.assertIsNotNone(self.lock.held())
            helper.release(self.cfg, "test")

    def test_the_worker_sends_a_datagram_and_falls_back_to_the_stream(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:        # a unix socket path must be short
            path, held, streamed = f"{d}/l.sock", Path(d) / "held", []
            ask = lambda request: privileged.ask_lockdown("stream", path, held, request, wait=0.3, send=lambda p, r: streamed.append(r) or {"status": "error"})   # noqa: E731
            lock = {"op": "lock", "record": {"kind": "breach"}}
            self.assertEqual(ask(lock)["status"], "error")        # no socket
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
                server.bind(path)
                self.assertEqual(ask(lock)["status"], "error")    # taken, but no record appeared
                self.assertEqual(json.loads(server.recv(65536)), {"kind": "breach"})
                held.touch()
                self.assertEqual(ask(lock)["status"], "ok")
                ask({"op": "unlock", "order": "x"})
            self.assertEqual([r["op"] for r in streamed], ["lock", "lock", "unlock"])


if __name__ == "__main__":
    unittest.main()
