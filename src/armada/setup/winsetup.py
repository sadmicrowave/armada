"""Set a Windows computer up as a worker, from this computer, over SSH (scope: docs/design/WINDOWS-WORKER-LOOP.md and WINDOWS-SPECIAL-USE.md): the same job `arm-setup install` does for a Linux server, with the Windows steps.

`WindowsInstaller` has the interface the add-worker flow already uses for any worker (`run_all()` returns the report rows, a `SetupError` says what failed and what to do): it writes this computer's own
configuration for the worker, makes the mailbox key, then runs the steps on the Windows computer (tools, layout, release, mailbox, the worker's files, the start task), clones the two mailbox repositories here
and proves the whole loop with a first job sent the way `arm-run` sends one. Every step is idempotent, so running it again continues from where it stopped."""
from . import refuse
import os
import subprocess
import time
from pathlib import Path

from .. import config, transport, updatecheck
from . import report as report_mod, winfiles, winlayout, winmailbox, winrelease, wintask, wintools
from .server import SetupError

FIRST_JOB = "win-status"


class WindowsInstaller:
    def __init__(self, conf, home, name, host, user, suggest=None, *, run=None, say=None, find_release=None, repos_factory=None, submit=None, sleep=time.sleep, release_commit=None, wait_s=120, styled=False, allow_unverified=False):
        self.conf, self.home, self.name, self.host, self.user = Path(conf), Path(home), name, host, user
        self.suggest = suggest or {}
        self.port = int(self.suggest.get("server.ssh_port", 22) or 22)
        self.run = run or wintools.ssh_runner(user, host, self.port)
        self.say = say or (lambda m: None)
        self.signers = self.home / "allowed_signers"                  # the keys whose signed release-win tags are trusted (docs/design/WINDOWS-UPDATE.md, S28)
        self.find_release = find_release or (lambda url, platform=None: winrelease.choose_release(url, self.signers, allow_unverified=allow_unverified))
        self.repos_factory, self.submit, self.sleep, self.wait_s = repos_factory, submit, sleep, wait_s
        self.release_commit = release_commit or os.environ.get("ARM_WINDOWS_RELEASE_COMMIT")          # for testing a commit that has no release tag yet; never needed in normal use
        self.report = []
        self.r = report_mod.Styler(styled=styled, verbose=False)          # the setup's own style for its progress rows (plain text without a terminal)

    # ---- helpers ----
    def note(self, what, status, detail=""):
        self.report.append((what, status, detail))
        self.say(self.r.note(status, what, detail))

    def step(self, what, fn, fix):
        try:
            return fn()
        except wintools.WinToolsError as e:
            self.report.append((what, "failed", f"{e.what}: {e.detail}"))
            raise refuse.error("win.step.failed", ("Step", what), ("Computer", self.host), steps=fix + ["Run the same command again: it continues from where it stopped."], what=e.what, detail=e.detail)

    # ---- this computer ----
    def client_config(self):
        """This computer's configuration for the worker: written once, kept as it is when it is already there."""
        if not self.conf.exists():
            self.conf.parent.mkdir(parents=True, exist_ok=True)
            self.conf.write_text(winfiles.windows_config(self.name, self.host, self.user, ssh_port=self.port, client_home=str(self.home)))
            self.note("your configuration", "written", str(self.conf))
        else:
            self.note("your configuration", "kept", str(self.conf))
        return config.load(self.conf)

    def mailbox_key(self, cfg):
        """The key this computer uses for the mailbox: made here if it is not there, with no other use. Returns the public half."""
        key = Path(transport.for_config(cfg).client_key(cfg))
        if not key.exists():
            key.parent.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key), "-C", f"{cfg.identity.name} mailbox"], capture_output=True, text=True)
            if r.returncode:
                raise refuse.error("win.key.not_made", reason=(r.stderr or r.stdout).strip())
            key.chmod(0o600)
            self.note("mailbox key", "made", str(key))
        else:
            self.note("mailbox key", "kept", str(key))
        return " ".join(Path(str(key) + ".pub").read_text().split()[:2])          # the key type and the key; a comment (which may hold spaces) is not sent, so nothing can ride along in the authorized_keys line

    def release(self, cfg):
        if self.release_commit:
            self.note("release", "not verified", "a commit was given by ARM_WINDOWS_RELEASE_COMMIT (testing only): its signature is not checked")
            return "(given)", self.release_commit
        entry = self.find_release(cfg.updates.source, platform="windows")
        if entry.get("error"):
            raise refuse.error("win.release.lookup_failed", steps=[f"Open {cfg.updates.source} in a browser on this computer; if it does not load, the connection to it is the problem"], reason=entry["error"])
        if entry.get("no_signers"):
            raise refuse.error("win.release.no_trust_list", steps=winrelease.trust_list_steps(self.signers), path=str(self.signers))
        if entry.get("skipped") and not entry.get("tag"):
            raise refuse.error("win.release.none_trusted", path=str(self.signers), tags=", ".join(entry["skipped"]))
        for skipped in (entry.get("skipped") or []) if entry.get("tag") else []:
            self.note("release tag", "skipped", f"{skipped}: not signed by a trusted key")
        if not entry.get("tag"):
            raise refuse.error("win.release.none")
        if entry.get("verified") is False:
            self.note("release", "not verified", f"no {self.signers.name} file here, so the tag's signature was not checked; to check it, list the project's signing key in {self.signers}")
        return entry["tag"], entry["commit"]

    def reach(self):
        """Before anything else: can this computer log in to the Windows computer over SSH and run PowerShell? A computer that is asleep, off, on another network or without key login is the most common failure, and
        it must not be reported as a failure of the first real step with advice about the internet."""
        try:
            wintools.parse_result(self.run(list(wintools.POWERSHELL), "Write-Output ('CT-RESULT ' + '{}')\n\n")[1])
        except wintools.WinToolsError as e:
            said = e.detail
            denied = any(w in said.lower() for w in ("permission denied", "publickey"))
            raise refuse.error("win.unreachable", ("Computer", self.host), ("Account", self.user), said=said.strip()[-300:] or "no answer",
                             steps=[f"Is it on, awake and on this network? Try: ssh {self.user}@{self.host} hostname",
                                    *([f"Key login is not set up for that account: ssh-copy-id {self.user}@{self.host}  (on Windows the key goes in C:\\ProgramData\\ssh\\administrators_authorized_keys for an administrator)"] if denied else []),
                                    "Run the same command again once that works: nothing was changed on it."])

    # ---- the whole job ----
    def run_all(self):
        self.reach()
        cfg = self.client_config()
        pub = self.mailbox_key(cfg)
        tag, commit = self.release(cfg)
        tools = self.step("tools", lambda: wintools.install(self.run), ["The computer needs internet access to github.com and python.org for git and Python."])
        self.note("tools", "installed" if tools.get("changed") else "ready", f"{tools['git']}; {tools['python']}")
        lay = self.step("accounts and folders", lambda: winlayout.ensure(self.run), ["Run this as an account that is an administrator on the Windows computer."])
        self.note("accounts and folders", "set up" if lay["changed"] else "ready", f"worker account {lay['user']}")
        rel = self.step("release", lambda: winrelease.fetch(self.run, cfg.updates.source, commit), [f"The computer must reach {cfg.updates.source}"])
        self.note("release", "fetched" if rel["changed"] else "ready", f"{tag} ({rel['commit'][:9]})")
        mb = self.step("mailbox", lambda: winmailbox.ensure(self.run, name=cfg.identity.name, key=pub), ["The OpenSSH server must be installed on the Windows computer (Settings > Optional features)."])
        self.note("mailbox", "set up" if mb["changed"] else "ready", f"account {mb['user']}; only git on two repositories")
        files = self.step("worker files", lambda: winfiles.ensure(self.run, winfiles.windows_config(cfg.identity.name, self.host, self.user, ssh_port=self.port), winfiles.pack_text()), [])
        self.note("worker files", "written" if files["changed"] else "ready", "configuration, job classes, clones of the mailbox")
        self.step("configuration check", lambda: winfiles.check_config(self.run), ["The Windows release on that computer is older than this computer's settings: a newer Windows release has to be published, then run arm-setup add-worker for it again."])
        self.note("configuration check", "ok", "the installed release reads the worker's configuration")
        task = self.step("worker task", lambda: (wintask.ensure(self.run), wintask.start(self.run))[0], [])
        self.note("worker task", "registered" if task["changed"] else "ready", "starts at boot as the worker account; started now")
        self.clone_here(cfg)
        self.first_job(cfg)
        return self.report

    def clone_here(self, cfg):
        from ..client import repo as client_repo
        repos = (self.repos_factory or client_repo.ClientRepos.from_config)(cfg)
        try:
            rows = repos.clone_all(self.home)
        except Exception as e:                       # ClientError carries a title and steps; say them plainly
            raise refuse.error("win.mailbox.unreachable", steps=list(getattr(e, "steps", []) or []) + [f"Try: ssh -i {transport.for_config(cfg).client_key(cfg)} {transport.for_config(cfg).mail_user(cfg)}@{self.host} true  (it must print the mail shell's refusal, not a password prompt)"], reason=str(getattr(e, "why", None) or e))
        self.note("your copies of the mailbox", "ready", ", ".join(r[0] for r in rows))
        self.repos = repos

    def first_job(self, cfg):
        """Send the pack's test job the way arm-run does and wait for its result: the worker is not set up until a job has gone there and come back."""
        from ..client import submit as client_submit
        jid = client_submit.new_job_id(FIRST_JOB)
        client_submit.push_job(self.repos, jid, client_submit.build_job(FIRST_JOB, {}))
        t0 = time.monotonic()
        res = None
        while time.monotonic() - t0 < self.wait_s:
            self.sleep(5)
            self.repos.pull_results()
            res = self.repos.read_result(jid)
            if res and res.get("status") not in ("running", "queued", "approved", "waiting"):
                break
        if not res or res.get("status") != "ok":
            self.report.append(("first job", "failed", f"{FIRST_JOB}: {(res or {}).get('status', 'no result yet')}"))
            said = winfiles.worker_error(self.run)
            raise refuse.error("win.first_job.failed", ("The worker said", said or "(its log could not be read)"),
                               steps=[f"See why: ssh {self.user}@{self.host} type C:\\ProgramData\\armada\\state\\worker.log", *(["A setting this computer wrote is not known to the Windows release on that computer: a newer Windows release has to be published, then run arm-setup add-worker for it again."] if "not a known setting" in said else []), "Run the same command again once it is fixed: nothing is set up twice."],
                               job=FIRST_JOB, status=(res or {}).get('status', 'no result within ' + str(self.wait_s) + ' seconds'))
        self.note("first job", "ok", f"{FIRST_JOB} ran on the Windows computer and came back")
