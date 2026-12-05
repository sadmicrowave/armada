"""arm-setup server: turn a clean Ubuntu or Debian machine into a worker, converging to the configuration.

Run as root on the server. Every step prints what it will do; --dry-run changes nothing. Steps are safe to repeat: each looks at the
machine first and does only what is missing. The order is fixed so that nothing is ever half-secured: accounts and folders, then code,
then the repository keys, then the hardening modules, then a check.
"""
from . import refuse
import json
import re
import shlex
import subprocess
import time
from pathlib import Path

from .. import approvals, calibration, config, render, transport, update
from . import assess as assess_mod
from . import detect as detect_mod
from . import hardening, questions, report, toml_out
from .report import sink as _sink
from ..words import plural


class SetupError(Exception):
    def __init__(self, title, why=None, steps=None, facts=None):
        """`title` is a fixed sentence; what a person named (a step, a unit, an account, a method) goes in `facts`, a list of (label, value) rows."""
        super().__init__(title)
        self.title, self.why, self.steps, self.facts = title, why, steps or [], list(facts or [])


def missing_steps(missing):
    """What to do when answers have no default: answer when asked, or give that answer on the command line."""
    first = sorted(missing)[0] if missing else "section.key"
    return ["Run arm-setup install again and answer each question that is asked.", f"Or give the answer on the command line, for example: arm-setup install --set {first}=<value>"]


EXIT_WAITING = 10          # the server half stopped because the repositories cannot be reached yet (the deploy keys are not added); run it again to continue
PREREQUISITES = (("python3-yaml", ["python3", "-c", "import yaml"]), ("git", ["git", "--version"]))



def alias_for(cfg, which):
    return transport.for_config(cfg).alias(cfg, which)


def remote_url(cfg, which):
    """The address of the worker's own clone: what the transport of the configuration says."""
    return transport.for_config(cfg).worker_url(cfg, which)


def ssh_config_text(cfg):
    return transport.for_config(cfg).worker_ssh_config(cfg)


def deploy_key_commands(cfg, pubkeys):
    """What the person runs on their own computer to add the two keys (queue read-only, results with write)."""
    rows = []
    for which, repo, rw in (("queue", cfg.github.queue_repo, False), ("results", cfg.github.results_repo, True)):
        f = f"{cfg.identity.name}-{which}.pub"
        rows.append((f, pubkeys.get(which, ""), f"gh repo deploy-key add {f} -R {cfg.github.owner}/{repo} -t {cfg.identity.name}-server" + (" --allow-write" if rw else "")))
    return rows


class ServerSetup:
    def __init__(self, host, source, *, ask=None, say=None, confirm=None, dry_run=True, given=None, use_defaults=False, rev=None,
                 systemctl=None, sysctl=None, sandbox=None, is_root=None, install=update.install_release, registry_installer=update.install_registry,
                 install_packages=None, wait_for_keys=0, sleep=time.sleep, clock=time.monotonic, ui=None, advanced=False, approver_pubkey=None, mailbox_pubkey=None, verbose=False, calibrator=calibration.measure, address=None):
        say = say or _sink()
        self.calibrator = calibrator
        self.address = address                          # how the administrator reached this computer (the worker's own configuration has no host)
        self.host, self.source, self.ask, self.say, self.confirm = host, Path(source), ask, say, confirm
        self.dry_run, self.given, self.use_defaults, self.rev = dry_run, given or {}, use_defaults, rev
        self.systemctl, self.sysctl, self.sandbox, self.install = systemctl, sysctl, sandbox, install
        self.registry_installer, self.install_packages = registry_installer, install_packages
        self.wait_for_keys, self._sleep, self._clock, self.ui = wait_for_keys, sleep, clock, ui
        self.advanced = advanced
        self.r = report.Styler(styled=ui is not None, verbose=verbose)          # prints notes, headings and commands in the setup's style (plain text without a terminal)
        self.mailbox_pubkey = mailbox_pubkey            # Direct: the PUBLIC key your computer uses for the mailbox
        self.approver_pubkey = approver_pubkey          # the administrator's approval PUBLIC key: lets this worker check approvals signed on their own computer
        self.is_root = is_root if is_root is not None else (lambda: __import__("os").geteuid() == 0)
        self.report = []                               # [(step, status, detail)]
        self.cfg = None
        self.facts = detect_mod.Facts()
        self.alert_url = ""

    # ---- helpers ----
    def note(self, step, status, detail=""):
        self.report.append((step, status, detail))
        self.say(self.r.note(status, step, detail))

    def run(self, argv, *, step, as_user=None):
        """Show it, then (unless dry run) run it. Returns the Result; a failure raises SetupError naming the command."""
        argv = ["runuser", "-u", as_user, "--", *argv] if as_user else list(argv)
        line = self.r.cmd(shlex.join(argv)) if not self.dry_run else "    $ " + shlex.join(argv)
        if line:
            self.say(line)
        if self.dry_run:
            from .host import Result
            return Result(0)
        r = self.host.run(argv)
        if not r.ok:
            raise refuse.error("setup.command.failed", ("Step", step), command=shlex.join(argv), said=r.out.strip()[:300])
        return r

    # ---- steps ----
    def preflight(self):
        facts = detect_mod.detect(self.host)
        self.facts = facts
        for what, value in facts.summary():
            self.say(self.r.kv(what, value))
        problem = facts.os_problem()
        if problem:
            raise refuse.error("server.machine.unsupported", problem=problem)
        if not self.dry_run and not self.is_root():
            raise refuse.error("server.not_root", steps=[assess_mod.as_admin("debian" if facts.os_id == "debian" else "ubuntu", "python3 -m armada.setup server")])
        self.note("checked the machine", "ok", f"{facts.os_id} {facts.os_version}")
        self.prerequisites()
        return facts

    def prerequisites(self):
        """Install what the worker itself needs that a fresh server may lack (the registry reader and git). Needs no question: they are not optional."""
        missing = [pkg for pkg, probe in PREREQUISITES if not self.host.run(probe).ok]
        if missing:
            self.say("\n  The worker needs " + ", ".join(missing) + ", which this machine lacks.")
            self.run(["apt-get", "install", "-y", *missing], step="install what the worker needs")
        self.note("prerequisites", "installed" if missing and not self.dry_run else "planned" if missing else "ok", ", ".join(missing))

    def configure(self, facts):
        if self.ui is not None:
            self.ui.begin(title="server")
        nested, missing = questions.collect("server", ask=self.ask, say=self.say, given=self.given, suggestions=facts.suggestions(), use_defaults=self.use_defaults, ui=self.ui, advanced=self.advanced,
                                            confirm="Show what would be done?" if self.dry_run else "Set up the server now?")
        if self.ui is not None:
            self.ui.finish()
        if missing:
            raise refuse.error("setup.answers.missing", steps=missing_steps(missing), missing=", ".join(missing))
        clean, problems = questions.validate_answers(nested)
        if problems:
            raise refuse.error("setup.config.invalid", problems="\n".join(problems))
        unknown = [m for m in clean["hardening"]["modules"] if m not in hardening.MODULES]
        if unknown:
            raise refuse.error("server.hardening.unknown", steps=[f"Remove {', '.join(unknown)} from hardening.modules in your answers or armada.toml, or use one of: {', '.join(hardening.MODULES)}."], names=", ".join(unknown))
        self.cfg = config.Config(clean)
        self.alert_url = (nested.get("alerts") or {}).get("url") or ""
        public = {sec: {k: v for k, v in vals.items() if not (sec == "alerts" and k == "url")} for sec, vals in nested.items()}
        text = toml_out.dump(public)                              # nothing private is written here: the alert address goes to secrets.env
        path = self.cfg.path("config_file")
        if self.ui is not None and not self.dry_run:                  # on a terminal the settings are not dumped: the answers were just reviewed, the file is named
            self.say(self.r.info(f"Your settings are written to {path}; the alert address, if any, is kept in the secrets file instead."))
        else:
            self.say(f"\n  The configuration, written to {path}:\n")
            self.say("    " + text.replace("\n", "\n    "))
            if self.alert_url:
                self.say("    (the alert address is private, so it is kept in the secrets file, not here)")
        if not self.dry_run:
            self.host.write(path, text, 0o644)
        self.note("configuration", "planned" if self.dry_run else "written", path)

    def accounts_and_folders(self):
        cfg = self.cfg
        if not self.host.run(["id", cfg.server.admin_user]).ok and not self.dry_run:
            raise refuse.error("server.admin_account.missing", ("Account", cfg.server.admin_user), steps=[f"adduser {cfg.server.admin_user}"])
        owner = self.host.run(["stat", "-c", "%U", cfg.path("queue_clone")])             # an install that already exists belongs to the account it was made for
        have = owner.out.strip() if owner.ok else ""
        if have and have not in ("root", "UNKNOWN", cfg.server.worker_user) and self.host.run(["id", have]).ok:
            raise refuse.error("server.worker_account.differs", ("Existing", have), ("This install", cfg.server.worker_user), steps=[f"Keep the existing account: arm-setup install --set server.worker_user={have}"], have=have)
        if not self.host.run(["id", cfg.server.worker_user]).ok:
            self.run(["useradd", "--system", "--create-home", "--home-dir", cfg.paths.worker_home, "--shell", "/usr/sbin/nologin", cfg.server.worker_user], step="create the worker account")
            self.note("worker account", "created", cfg.server.worker_user)
        else:
            self.note("worker account", "exists", cfg.server.worker_user)
        w = cfg.server.worker_user
        for path, mode, owner, group in ((cfg.paths.code, "755", "root", "root"), (cfg.paths.config, "755", "root", "root"),
                                         (cfg.paths.state_root, "750", w, w), (f"{cfg.paths.worker_home}/.ssh", "700", w, w)):
            self.run(["install", "-d", "-m", mode, "-o", owner, "-g", group, path], step="create folders")
        secrets = cfg.path("secrets")
        if not self.host.exists(secrets):
            if not self.dry_run:
                self.host.write(secrets, "# Secrets only (API keys, alert tokens). Never put these in armada.toml.\n", 0o640)
                self.host.run(["chown", f"root:{w}", secrets])
            self.note("secrets file", "planned" if self.dry_run else "created", f"{secrets} (empty; owner root, group {w}, mode 640)")
        self.store_alert_address(secrets)
        self.note("folders", "ok")

    def store_alert_address(self, secrets):
        """The alert address is a private topic name (anyone who knows it can read the alerts), so it lives in the secrets file with the other secrets."""
        if self.dry_run or not self.alert_url:
            return
        text = self.host.read(secrets) or "# Secrets only (API keys, alert tokens). Never put these in armada.toml.\n"
        self.host.write(secrets, config.set_env_var(text, "ARM_ALERT_URL", self.alert_url), 0o640)
        self.host.run(["chown", f"root:{self.cfg.server.worker_user}", secrets])

    def install_approver(self):
        """Give the worker the key whose signed approvals it will accept (root-owned, in its own file: a key trusted for release tags is never trusted for this)."""
        if not self.approver_pubkey:
            return
        path = self.cfg.path("approvers")
        try:
            text = approvals.with_approver(self.host.read(path), self.approver_pubkey)
        except ValueError as e:
            self.note("approver key", "failed", str(e))
            return
        if self.dry_run:
            self.note("approver key", "planned", f"approvals signed with {approvals.fingerprint(self.approver_pubkey)} will be accepted")
            return
        self.host.write(path, text, 0o644)
        self.note("approver key", "installed", f"approvals signed with {approvals.fingerprint(self.approver_pubkey)} are accepted; no login is needed to approve jobs")

    def remove_legacy_commands(self):
        """Earlier installs named the commands after the install (`<name>` and `<name>-update`). The update wrapper is a root-run installer, so a copy that nothing
        uses any more is removed rather than left lying around."""
        n = self.cfg.identity.name
        gone = [p for p in (f"/usr/local/bin/{n}", f"/usr/local/sbin/{n}-update")
                if p not in (f"{render.BIN_DIR}/{render.WORKER_CMD}", f"{render.SBIN_DIR}/{render.UPDATE_CMD}") and self.host.exists(p)]
        for p in gone:
            if not self.dry_run:
                self.host.remove(p)
            self.note("old command", "planned" if self.dry_run else "removed", p)
        if gone:
            self.note("old command names", "planned" if self.dry_run else "removed", ", ".join(gone))

    def install_code(self):
        cfg = self.cfg
        rev = self.rev or self.host.run(["git", "-C", str(self.source), "rev-parse", "HEAD"]).out.strip()
        if not update.REV_RE.match(rev):
            raise refuse.error("server.release.unknown", source=self.source)
        where = f"release {rev[:9]} into {cfg.paths.code}"
        if self.dry_run:
            files = update.desired_files(self.source, cfg)
            self.note("code, units and wrappers", "planned", f"{plural(len(files), 'file')}, {where}")
            return
        report = self.install(self.source, cfg, rev, prefix=str(self.host.root), sandbox=self.sandbox, systemctl=self.systemctl, sysctl=self.sysctl, out=self.say)
        if not report.ok:
            raise refuse.error("server.install.refused", errors="; ".join(report.errors))
        self.note("code, units and wrappers", "installed", f"{plural(len(report.updated), 'file')}, {where}")

    def calibrate(self):
        """Time the steps that depend only on this computer and keep the seconds in the worker's state: its first, free speed measurement. Never stops an install."""
        cfg = self.cfg
        if self.dry_run:
            self.note("speed measurement", "planned", "four short steps that depend only on this computer, timed once")
            return
        try:
            measured = self.calibrator(self.host.path(f"{cfg.paths.code}/lib/armada"))
            if not measured:
                self.note("speed measurement", "skipped", "none of its steps could run here")
                return
            where = f"{cfg.path('state')}/calibration.json"
            self.host.run(["install", "-d", "-m", "750", "-o", cfg.server.worker_user, "-g", cfg.server.worker_user, cfg.path("state")])
            self.host.write(where, json.dumps({"at": int(time.time()), "phases": measured}, indent=1) + "\n", 0o640)
            self.host.run(["chown", f"{cfg.server.worker_user}:{cfg.server.worker_user}", where])
            self.note("speed measurement", "recorded", ", ".join(f"{k} {v} s" for k, v in measured.items()))
        except Exception as e:                                   # the measurement is extra: whatever goes wrong, the install goes on
            self.note("speed measurement", "skipped", f"{type(e).__name__}: {e}")

    def mailbox(self):
        """Direct transport: the mailbox account, the worker's two bare repositories, and the one key that may use them. Nothing here reaches GitHub or any other machine."""
        cfg, w = self.cfg, self.cfg.server.worker_user
        t = transport.for_config(cfg)
        mail, home = t.mail_user(cfg), cfg.path("mailbox")
        if not self.host.run(["id", mail]).ok:
            self.run(["useradd", "--system", "--user-group", "--home-dir", home, "--no-create-home", "--shell", "/bin/sh", mail], step="create the mailbox account")
            self.note("mailbox account", "created", f"{mail} (its key can run only git on the two repositories)")
        else:
            self.note("mailbox account", "exists", mail)
        groups = self.host.run(["id", "-nG", w]).out.split() if self.host.run(["id", w]).ok else []
        if mail not in groups:
            self.run(["usermod", "-aG", mail, w], step="let the worker read the mailbox")       # the worker reads the queue through this group
        self.run(["install", "-d", "-m", "750", "-o", mail, "-g", mail, home], step="create the mailbox folder")
        self.run(["install", "-d", "-m", "755", "-o", "root", "-g", "root", f"{home}/.ssh"], step="create the mailbox's key folder")
        for which, owner in (("queue", mail), ("results", w)):                 # jobs come in through the mailbox account; results are written by the worker and only read through it
            path = t.repo_path(cfg, which)
            if not self.host.exists(path + "/HEAD"):
                self.run(["git", "init", "--bare", "--quiet", "-b", "main", path], step=f"create the {which} repository")
                if which == "queue":        # the mailbox account writes it and the worker reads it through the group. NOT the results: the worker's services run with RestrictSUIDSGID, which refuses git's group-shared (setgid) object files ("unable to create temporary file")
                    self.run(["git", "-C", path, "config", "core.sharedRepository", "group"], step=f"let the group read the {which} repository")
                self.run(["chown", "-R", f"{owner}:{mail}", path], step=f"hand the {which} repository to {owner}")
                self.run(["chmod", "-R", "u+rwX,g+rX,o-rwx", path], step=f"close the {which} repository to everyone else")
                if which == "results":      # new folders inherit the mailbox group from their parent (the kernel does it; nothing calls chmod, which the sandbox refuses), so the mailbox account can read what the worker adds
                    self.run(["find", path, "-type", "d", "-exec", "chmod", "g+s", "{}", "+"], step="make new results folders belong to the mailbox group")
                self.note(f"{which} repository", "created", path)
            else:
                self.note(f"{which} repository", "exists", path)
        gitconfig = self.host.read(f"{cfg.paths.worker_home}/.gitconfig") or ""
        for which in ("queue", "results"):                                       # git refuses another account's repository unless told it is meant
            path = t.repo_path(cfg, which)
            if path not in gitconfig:
                self.run(["git", "config", "--global", "--add", "safe.directory", path], step="allow the worker to read the mailbox", as_user=w)
        keyfile = f"{cfg.paths.config}/mailbox-client.pub"
        if self.mailbox_pubkey and self.mailbox_pubkey.strip().startswith("ssh-") and not self.dry_run:
            self.host.write(keyfile, self.mailbox_pubkey.strip() + "\n", 0o644)           # a public key: it only lets that computer in, and only to the mailbox shell
        pub = (self.host.read(keyfile) or "").strip()
        if pub.startswith("ssh-"):
            if not self.dry_run:
                self.host.write(f"{home}/.ssh/authorized_keys", f'restrict,command="{render.mail_shell_path(cfg)}" {pub}\n', 0o644)
            self.note("mailbox key", "installed", "your computer's key, allowed to run only the mailbox shell")
        else:
            self.note("mailbox key", "waiting", f"your computer's key arrives with arm-setup install ({keyfile})")
        self.note("repository keys", "ready", "none needed for Direct")
        return {}

    def deploy_keys(self):
        cfg, w = self.cfg, self.cfg.server.worker_user
        keydir, pubs = f"{cfg.paths.worker_home}/.ssh", {}
        for which in ("queue", "results"):
            key = f"{keydir}/id_{which}"
            if not self.host.exists(key):
                self.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{cfg.identity.name}-{which}", "-f", key], step="create a deploy key", as_user=w)
            pubs[which] = (self.host.read(key + ".pub") or "").strip()
        if not self.dry_run:
            self.host.write(f"{keydir}/config", ssh_config_text(cfg), 0o600)
            self.host.run(["chown", f"{w}:{w}", f"{keydir}/config"])
            for which, pub in pubs.items():           # public halves only: readable by the administrator, so arm-setup on their computer can add them to GitHub for them
                if pub:
                    self.host.write(f"{cfg.paths.config}/deploy-keys/{which}.pub", pub + "\n", 0o644)
        self.note("repository keys", "ready")
        return pubs

    def reachable(self, which):
        cfg, w = self.cfg, self.cfg.server.worker_user
        # no --exit-code: a brand-new, empty repository is reachable too
        return self.host.run(["runuser", "-u", w, "--", "git", "ls-remote", remote_url(cfg, which)]).ok

    def wait_until_reachable(self, pending):
        """Wait (up to wait_for_keys seconds) for the repositories to become reachable: the person, or arm-setup on their computer, is adding the deploy keys."""
        self.say(f"\n  Waiting for the deploy keys to be added to GitHub (up to {self.wait_for_keys} s)...")
        deadline, last = self._clock() + self.wait_for_keys, self._clock()
        while pending and self._clock() < deadline:
            self._sleep(5)
            pending = [w for w in pending if not self.reachable(w)]
            if pending and self._clock() - last >= 30:
                last = self._clock()
                self.say(f"    still waiting for: {', '.join(pending)}")
        return pending

    def adopt_clone(self, which, dest):
        """A clone that is already there must follow the connection the configuration now says: an install that used GitHub and is set up again for Direct (or the other way) would
        otherwise keep fetching from the old place, and no job sent the new way would ever arrive (seen on a real machine). For Direct the mailbox is filled from the clone first when it is empty,
        so the registry and the history are not lost."""
        cfg, w = self.cfg, self.cfg.server.worker_user
        want = remote_url(cfg, which)
        have = self.host.run(["git", "-C", dest, "remote", "get-url", "origin"], ) if not self.dry_run else None
        if have is not None and have.ok and have.out.strip() == want:
            self.note(f"{which} clone", "exists")
            return
        if self.dry_run:
            self.note(f"{which} clone", "planned", f"would point at {want}")
            return
        t = transport.for_config(cfg)
        if t.kind == "direct":
            bare = t.repo_path(cfg, which)
            if not self.host.run(["git", "-C", bare, "rev-parse", "--verify", "-q", "refs/heads/main"]).ok:         # the mailbox is empty: give it what the clone has
                for argv in transport.copy_history_commands(dest, bare):
                    self.host.run(argv)
                mail = t.mail_user(cfg)
                owner = mail if which == "queue" else w
                self.run(["chown", "-R", f"{owner}:{mail}", bare], step=f"hand the {which} repository to {owner}")
                self.run(["chmod", "-R", "u+rwX,g+rX,o-rwx", bare], step=f"close the {which} repository to everyone else")
                if which == "results":
                    self.run(["find", bare, "-type", "d", "-exec", "chmod", "g+s", "{}", "+"], step="make new results folders belong to the mailbox group")
                self.note(f"{which} history", "copied", "into the mailbox")
        self.run(["git", "-C", dest, "remote", "set-url", "origin", want], step=f"point the {which} clone at its new address", as_user=w)
        self.note(f"{which} clone", "repointed", want)

    def clones(self, pubs):
        cfg, w = self.cfg, self.cfg.server.worker_user
        todo = [(which, dest) for which, dest in (("queue", cfg.path("queue_clone")), ("results", cfg.path("results_clone")))]
        pending = []
        for which, dest in todo:
            if self.host.exists(dest + "/.git"):
                self.adopt_clone(which, dest)
                if not self.dry_run and transport.for_config(cfg).kind == "github" and not self.reachable(which):          # a clone that was just pointed at GitHub: its deploy key may not be there yet (an install moved from Direct)
                    pending.append(which)
            elif not self.dry_run and not self.reachable(which):
                pending.append(which)
        if pending and self.wait_for_keys:
            pending = self.wait_until_reachable(pending)
        for which, dest in todo:
            if self.host.exists(dest + "/.git") or which in pending:
                continue
            if not self.dry_run:
                self.run(["git", "clone", "--quiet", remote_url(cfg, which), dest], step=f"clone the {which} repository", as_user=w)
            self.note(f"{which} clone", "planned" if self.dry_run else "cloned")
        if pending:
            self.say("\n  The server cannot reach your repositories yet. Its two public keys must be added to GitHub (arm-setup on your computer does this for you")
            self.say("  when GitHub's `gh` command is available; otherwise do it by hand). Then run this command again; it continues from here.\n")
            for fname, pub, cmd in deploy_key_commands(cfg, pubs):
                self.say(f"    echo '{pub}' > {fname}\n    {cmd}\n")
            self.note("repository clones", "waiting", "add the deploy keys, then run again")
        return bool(pending)

    def reach_host(self):
        """The address to print in a hint: the configured host, else the one the administrator used to reach this computer (the worker's own configuration has no host)."""
        return self.cfg.server.host or self.address or "<this computer>"

    def registry_step(self):
        """Install the job registry the worker will trust (the queue repository's, validated; the core pack on a brand-new install)."""
        if self.dry_run:
            self.note("job registry", "planned", "installed from the queue repository (validated first), or the core pack on a fresh install")
            return
        try:
            result = self.registry_installer(self.cfg, self.source, run=lambda argv: (lambda r: (r.rc, r.out))(self.host.run(argv)), prefix=str(self.host.root),
                                             install_packages=self.install_packages, out=self.say)
        except update.FetchError as e:                                     # the worker could not even read the queue repository: not a problem with its contents
            c = self.cfg
            raise refuse.error("server.queue.unreadable", steps=[f"See the real reason: ssh -t {c.server.admin_user}@{self.reach_host()} 'sudo -u {c.server.worker_user} git -C {c.path('queue_clone')} fetch origin'",
                              "If it says Permission denied (publickey): run arm-setup install again; it adds the missing deploy key on GitHub.",
                              "If it says could not resolve host, or timed out: check the server's internet connection, then run arm-setup install again.",
                              "If it says cannot change to the folder, Permission denied: the folder belongs to another account. ls -l shows the owner; run arm-setup install --set server.worker_user=<that owner>."], reason=str(e))
        except update.InstallError as e:
            g = self.cfg.github
            raise refuse.error("server.registry.not_installed", steps=[f"Open registry.yaml on the main branch of https://github.com/{g.owner}/{g.queue_repo}",
                              "In registry.yaml, change the line or setting the message above names, and commit it to main.",
                              "Then run arm-setup install again."], reason=str(e))
        self.note("job registry", result)

    def hardening_step(self):
        cfg, results = self.cfg, {}
        offered = [m for m in cfg.hardening.offered if m in hardening.MODULES and m not in cfg.hardening.modules]
        total = len(cfg.hardening.modules) + (0 if self.use_defaults else len(offered))
        for i, mid in enumerate(list(cfg.hardening.modules) + offered, 1):
            mod = hardening.MODULES[mid]
            optional = mid in offered                                       # a whole-machine protection on a shared or special-use computer: offered, skipped unless the person says yes
            if optional and self.use_defaults:
                results[mid] = {"status": "declined", "detail": f"offered, not applied: it affects {mod.affects}, and --yes takes none of those"}
                self.note(f"hardening: {mid}", "declined", results[mid]["detail"])
                continue
            present = (lambda info, i=i, optional=optional: self.ui.protection({**info, "index": i, "total": total, **({"default_skip": True, "tag": "your choice", "rows": info.get("rows", []) + [("Default", "skip: it changes the whole machine for every user")]} if optional else {})})) if self.ui is not None else None
            status, detail = hardening.run_module(mod, self.host, cfg, dry_run=self.dry_run, out=self.say, confirm=(lambda q: False) if optional and self.confirm is None else self.confirm, present=present)
            results[mid] = {"status": status, "detail": detail}
            self.note(f"hardening: {mid}", status, detail)
        if not self.dry_run:
            self.host.write(f"{cfg.paths.config}/hardening.json", json.dumps(results, indent=2, sort_keys=True) + "\n", 0o644)
        return results

    def hold_timers(self):
        """Make sure the job loop is NOT running (an earlier run of this setup may have started it): a worker whose setup failed does not fetch or start jobs."""
        cfg = self.cfg
        for part in ("fetch.timer", "step.timer", "registry-sync.timer", "update.timer"):
            self.host.run(["systemctl", "disable", "--now", cfg.unit(part)])
        self.note("timers", "stopped", "the setup did not finish, so the job loop is off")

    def start_timers(self):
        cfg = self.cfg
        timers = ([cfg.unit("fetch.timer"), cfg.unit("step.timer")] + ([cfg.unit("update.timer")] if cfg.updates.mode == "signed-tags" else [])
                  + [cfg.unit("registry-sync.timer")])
        for t in timers:
            self.run(["systemctl", "enable", "--now", t], step="start the timers")
        self.note("timers", "planned" if self.dry_run else "running", ", ".join(timers))
        if self.dry_run:
            self.note("root helper", "planned", cfg.unit("helper.socket"))
            return
        state = update.sync_helper_socket(cfg, systemctl=lambda *a: self.run(["systemctl", *a], step="start the root helper"), prefix=str(self.host.root))
        self.note("root helper", "running" if state == "started" else "failed", cfg.unit("helper.socket") if state == "started" else state)

    @property
    def waiting(self):
        return any(status == "waiting" for _, status, _ in self.report)

    def run_all(self):
        """Returns the report. Raises SetupError for anything that must stop the wizard (the report so far is in self.report)."""
        self.say(self.r.head("Checking this machine"))
        facts = self.preflight()
        self.say(self.r.head("Configuration"))
        self.configure(facts)
        self.say(self.r.head("Accounts and folders"))
        self.accounts_and_folders()
        self.say(self.r.head("Code"))
        self.install_code()
        self.calibrate()
        self.remove_legacy_commands()
        self.install_approver()
        self.say(self.r.head("Repository access"))
        pubs = self.mailbox() if transport.for_config(self.cfg).kind == "direct" else self.deploy_keys()
        if self.clones(pubs):
            return self.report
        self.say(self.r.head("Job registry"))
        self.registry_step()
        self.say(self.r.head("Hardening"))
        results = self.hardening_step()
        failed = {m: r["detail"] for m, r in results.items() if r["status"] == "failed"}
        if failed and not self.dry_run:
            self.hold_timers()
            raise refuse.error("server.protection.failed", steps=["Nothing is running: the job timers are off, and no job can be sent to it.", "Read the reason above and fix it, then run the same command again: it continues from here.",
                              "A protection that says 'applied, but the check still fails' is one the setup could not make work on this machine; the reason is the machine's own message."], failed="; ".join(f"{m}: {d}" for m, d in failed.items()))
        self.say(self.r.head("Starting"))
        self.start_timers()
        return self.report
