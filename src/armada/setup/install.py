"""arm-setup install: the whole setup from your own computer, in one command.

  1. connect to the server over SSH (key login) and learn about it, so the questions start from sensible suggestions and an unsupported machine is refused up front;
  2. ask every question once, here;
  3. set up this side (your configuration, the two private repositories, the clones);
  4. send the release to the server and run the server half there over `ssh -t` (you type the administrator's sudo password once, and only the server sees it);
  5. while it runs, take the server's public deploy keys from where it publishes them and add them to GitHub with `gh`, so nothing is copied by hand;
  6. send a first job through the whole loop and check the connection.

Nothing is left behind on the server: the folder it received the release in, which also holds your answers, is removed when it finishes.
"""
from . import refuse
import hashlib
import io
import json
import socket
import re
import shlex
import subprocess
import sys
import tarfile
import shlex
import time
import tomllib
from pathlib import Path

from .. import cards, config, transport
from .. import ui as ui_mod
from ..admin.ssh import Ssh
from ..client.repo import ClientError
from . import detect, keys as keys_mod, ptyrun, questions, report, toml_out
from .client import ClientSetup
from .remote import RemoteHost
from .server import EXIT_WAITING, SetupError, missing_steps
from .report import sink as _sink

CONNECTION = {"server.host", "server.admin_user", "server.ssh_port"}
REMOTE_DIR = re.compile(r"^/tmp/arm-install\.[A-Za-z0-9]{6,12}$")


def flat(nested):
    return {f"{s}.{k}": v for s, d in nested.items() for k, v in d.items()}


def merge(*parts):
    out = {}
    for p in parts:
        for section, values in p.items():
            out.setdefault(section, {}).update(values)
    return out


def archive_source(source, run=subprocess.run):
    """(tar bytes, revision, dirty): the committed files of the checkout (no history, no untracked or ignored files). A folder that is not a git checkout is
    tarred as it is and identified by the hash of its contents."""
    src = Path(source)
    if (src / ".git").exists():
        r = run(["git", "-C", str(src), "archive", "--format=tar", "HEAD"], capture_output=True)
        if r.returncode:
            raise refuse.error("install.package.failed", reason=(r.stderr or b"").decode("utf-8", "replace")[:200])
        rev = run(["git", "-C", str(src), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        dirty = bool(run(["git", "-C", str(src), "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True).stdout.strip())
        return r.stdout, rev, dirty
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for d in ("src", "templates", "packs"):
            if (src / d).is_dir():
                t.add(src / d, arcname=d, filter=lambda i: None if "__pycache__" in i.name or i.name.startswith(".") else i)
    data = buf.getvalue()
    return data, hashlib.sha1(data).hexdigest(), False


def remote_dir(ssh):
    """A private (mode 0700) working folder on the server. The name is checked against a strict pattern before it is ever used or removed."""
    r = ssh.capture("umask 077; mktemp -d /tmp/arm-install.XXXXXX")
    d = (r.stdout or "").strip()
    if r.returncode or not REMOTE_DIR.match(d):
        raise refuse.error("install.workdir.failed", reason=(r.stderr or d)[:200])
    return d


def published_tip(url, branch="main", run=subprocess.run):
    """The commit at the tip of the release branch of the release source, or None when it cannot be asked (no network)."""
    try:
        r = run(["git", "ls-remote", url, f"refs/heads/{branch}"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (r.stdout or "").split()
    return out[0] if r.returncode == 0 and out else None


def release_notice(source, rev, url, run=subprocess.run):
    """What `arm-admin apply` would NOT do for a worker installed from this checkout: the card text (rows, why, steps) when the checkout's commit is not the release the other workers get, else None.
    (Seen: a third worker was installed from an unmerged branch; apply, which only installs published commits, could neither compare nor safely replace it.)"""
    tip = published_tip(url, run=run) if url else None
    if not tip or not rev or tip == rev:
        return None
    has = lambda sha: run(["git", "-C", str(source), "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0      # noqa: E731
    anc = lambda a, b: run(["git", "-C", str(source), "merge-base", "--is-ancestor", a, b], capture_output=True).returncode == 0       # noqa: E731
    if has(tip) and anc(rev, tip):
        return ("older", [("This checkout", rev[:9]), ("Published release", tip[:9])], "This checkout is older than the published release, so this worker will be behind the ones that were updated.",
                ["Update the checkout first (git pull), then run this again.", "Or install this one now and bring every worker up later: arm-admin apply"])
    return ("unpublished", [("This checkout", rev[:9]), ("Published release", tip[:9])],
            "This checkout's commit is not on the release branch of the release source. A worker installed from it runs something arm-admin apply cannot compare or safely replace, and it will differ from the workers that run the published release.",
            ["Publish it first: merge it into the release branch, then install.", "Or carry on for a test machine, then replace it later: arm-admin apply --force --worker <its name>"])


def deliver_source(ssh, source, archive=archive_source, say=None, published=None):
    """Send the committed files of the checkout to a fresh working folder on the server. Returns (folder, revision, size). `published`: the release source's address; when given, a checkout that is
    not the release `arm-admin apply` would install is said so before anything is sent."""
    say = say or _sink()
    data, rev, dirty = archive(source)
    note = release_notice(source, rev, published) if published else None
    if note:
        ui_mod.say("This is not the release the other workers get", *note[1], cards.Why(note[2]), tag="NOTICE", color=ui_mod.YELLOW, steps=note[3], steps_label="What to do", stream=sys.stderr)
    if dirty:
        ui_mod.say("You have uncommitted changes", ("The server gets", f"the last commit, {rev[:9]}"), "The changes you have not committed are not included.",
                   tag="NOTE", color=ui_mod.YELLOW, stream=sys.stderr)
    d = remote_dir(ssh)
    r = ssh.send(f"tar -xf - -C {d}", data)
    if r.returncode:
        raise refuse.error("install.send.failed", reason=(r.stderr or b"").decode("utf-8", "replace")[:200])
    return d, rev, len(data)


def remove_remote_dir(ssh, d):
    if d and REMOTE_DIR.match(d):
        try:
            ssh.capture(f"rm -rf {d}")
        except ClientError:
            pass


class Installer:
    def __init__(self, source, *, ssh_factory, local, say=None, ask=None, given=None, use_defaults=False, dry_run=False, repos_factory=None,
                 wait_for_keys=900, poll_s=5, verify=None, sleep=time.sleep, archive=archive_source, home=None, ui=None, advanced=False, interactive=None, verbose=False, config_path=None, targeted=False, suggest=None, resolve4=None):
        say = say or _sink()
        self.resolve4 = resolve4 or (lambda host, port: socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0])       # the worker's IPv4 address, asked of the network again
        self.config_override, self.targeted, self.suggest = config_path, targeted, dict(suggest or {})      # targeted: adding one worker, with its own configuration file and folder
        self.source, self.ssh_factory, self.machine, self.say, self.ask = Path(source), ssh_factory, local, say, ask
        self.given, self.use_defaults, self.dry_run, self.repos_factory = dict(given or {}), use_defaults, dry_run, repos_factory
        self.wait_for_keys, self.poll_s, self.verify, self._sleep, self.archive = wait_for_keys, poll_s, verify, sleep, archive
        self.home = Path(home) if home else Path(local.env.get("HOME", "~")).expanduser() / ".armada"
        self.ssh = self.cfg = self.facts = None
        self.ui, self.advanced = ui, advanced
        self.verbose = verbose
        self.r = report.Styler(styled=ui is not None, verbose=verbose)
        self.interactive = interactive or ptyrun.run_capture          # runs a command on the person's own terminal and returns (exit code, what it printed)
        self.report = []
        self.held = []                  # lines kept back while the question screen is up (printing in the middle of it would corrupt the redraw)

    # ---- what an earlier run left behind ----
    def config_file(self):
        if self.config_override:
            return str(self.config_override)
        return str(Path(self.machine.env.get("HOME", "~")).expanduser() / ".config" / "armada" / "armada.toml")

    def answers_file(self):
        return str(self.home / "install-answers.toml")

    def previous_answers(self):
        """The answers of an earlier run, as defaults for this one: running install again never starts from a blank page. They come from the configuration the
        client half wrote and from the full set of answers saved at the end of the questions (the server's questions are not in the client's configuration)."""
        out = {}
        for path in (self.config_file(), self.answers_file()):
            try:
                raw = tomllib.loads(self.machine.read(path) or "")
            except (OSError, ValueError):
                continue
            out.update({k: v for k, v in flat(raw).items() if k in questions.BY_KEY})
        return out

    def save_answers(self, nested):
        """Keep every answer except secrets (those live only in the server's secrets file) so the next run can offer them again."""
        if self.dry_run:
            return
        keep = {sec: {k: v for k, v in vals.items() if not questions.BY_KEY.get(f"{sec}.{k}", {}).get("secret")} for sec, vals in nested.items()}
        self.home.mkdir(parents=True, exist_ok=True)
        self.machine.write(self.answers_file(), toml_out.dump(keep, full=True), 0o600)

    @property
    def state_file(self):
        return self.home / "install-state.json"

    def progress(self):
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}

    def mark(self, phase, **info):
        """Remember a finished phase so a stopped install can carry on from there. A preview never writes it."""
        if self.dry_run:
            return
        state = self.progress()
        state[phase] = {"at": int(time.time()), **info}
        if phase == "server":
            state.pop("job", None)                 # a new server setup means the first job has not been proven yet
        self.home.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(state))

    def resumable(self):
        """True when the server was set up by an earlier run but its first job never finished, and the configuration is still there."""
        st = self.progress()
        if self.dry_run or "server" not in st or "job" in st or not self.machine.exists(self.config_file()):
            return False
        try:
            _data, rev, dirty = self.archive(self.source)
        except Exception:
            return False
        return rev == st["server"].get("rev") and not dirty             # a changed release must be installed again, not skipped

    def resume_first_job(self):
        clean, problems = config.validate(tomllib.loads(self.machine.read(self.config_file()) or ""))
        if problems:
            raise refuse.error("install.config.stale", steps=["Run arm-setup install again and answer the questions."], problems="\n".join(problems))
        self.cfg = config.Config(clean, self.config_file())
        self.first_job()
        return self.report

    def note(self, step, status, detail=""):
        self.report.append((step, status, detail))
        self.out(self.r.note(status, step, detail))

    def out(self, line):
        """Print now, or hold until the questions are done when the question screen is up."""
        if self.ui is not None and not getattr(self, "asked", False):
            self.held.append(line)
        else:
            self.say(line)

    def flush(self):
        for line in self.held:
            self.say(line)
        self.held = []

    # ---- 1. connect and learn ----
    def connect(self):
        """The connection questions (their own short pass), then log in and look at the server."""
        self.held = []
        self.asked = False
        if self.ui is not None:
            self.ui.begin(title="install")
            self.ui.total_hint = questions.count_to_ask(("client", "server"), self.given, advanced=self.advanced)
        else:
            self.say("\nConnecting to the server")
        conn, missing = questions.collect("client", ask=self.ask, say=self.say, given=self.given, use_defaults=self.use_defaults, only=CONNECTION, ui=self.ui, advanced=self.advanced,
                                          suggestions={**self.suggest, **self.previous_answers()})
        if missing:
            raise refuse.error("setup.answers.missing", steps=missing_steps(missing), missing=", ".join(missing))
        c = conn.get("server", {})
        self.ssh = self.ssh_factory(c["host"], c["admin_user"], c.get("ssh_port", 22))
        try:
            self.ssh.capture("true")
        except ClientError as e:
            raise refuse.error("install.ssh.login_failed", ("Host", c["host"]), steps=["Install your SSH key on the server first (this asks for its password once):", f"ssh-copy-id {self.ssh.target}",
                                                                      "If SSH is not on port 22, run this again with --advanced, which asks for the port."], why=e.why)
        self.facts = detect.detect(RemoteHost(self.ssh))
        for what, value in self.facts.summary():
            self.out(self.r.kv(what, value))
        problem = self.facts.os_problem()
        if problem:
            raise refuse.error("install.server.unsupported", problem=problem)
        self.note("connected to the server", "ok", f"{self.ssh.target}, {self.facts.os_id} {self.facts.os_version}")
        self.existing_worker = self.server_worker_account()
        return conn

    def server_worker_account(self):
        """The worker account an install already on this server runs as (from its own configuration), or None. Installing again, from a new computer, after a rename or with the
        saved answers lost, must keep that account: a second one would leave the first's repositories and state unreadable."""
        name = self.given.get("identity.name") or self.previous_answers().get("identity.name") or "armada"
        try:
            r = self.ssh.capture(f"cat /etc/{shlex.quote(str(name))}/armada.toml 2>/dev/null")
            account = (tomllib.loads(r.stdout or "").get("server") or {}).get("worker_user")
        except (ClientError, ValueError, OSError, AttributeError):
            return None
        return account if isinstance(account, str) and account else None

    # ---- 2. questions ----
    def ask_everything(self, conn):
        """Every other question, as one flow (so the up arrow can walk back through all of them). Returns the answers, or BACK if the person stepped back to
        the connection questions."""
        if self.ui is None:
            self.say("\nQuestions")
        given = {**({"server.worker_user": self.existing_worker} if getattr(self, "existing_worker", None) else {}), **self.given, **flat(conn)}       # an explicit answer still wins
        pre = [(questions.BY_KEY[k]["label"], questions.show(v)) for k, v in flat(conn).items() if k in questions.BY_KEY]
        rest, missing = questions.collect(("client", "server"), ask=self.ask, say=self.say, given=given, suggestions={**self.facts.suggestions(), **self.suggest, **self.previous_answers()}, use_defaults=self.use_defaults,
                                          ui=self.ui, allow_back=self.ui is not None, pre_items=pre, advanced=self.advanced,
                                          confirm="Show what would be done?" if self.dry_run else "Set everything up now?")
        if rest is questions.BACK:
            return questions.BACK
        if self.ui is not None:
            self.ui.finish()
        self.asked = True
        self.flush()
        if missing:
            raise refuse.error("setup.answers.missing", steps=missing_steps(missing), missing=", ".join(missing))
        nested = merge(conn, rest)
        clean, problems = questions.validate_answers(nested)
        if problems:
            raise refuse.error("setup.config.invalid", problems="\n".join(problems))
        self.cfg = config.Config(clean)
        try:                                                           # from here on the worker's own IPv6 setting decides how this computer connects to it (see admin.ssh.family_for)
            from ..admin.ssh import family_for
            self.ssh.family = family_for(self.cfg)
        except AttributeError:
            pass
        self.save_answers(nested)
        return nested

    def settle(self):
        """Connect, then ask everything; if the person steps back to the connection questions, do that part again (their answers are ready to change)."""
        while True:
            conn = self.connect()
            nested = self.ask_everything(conn)
            if nested is not questions.BACK:
                return nested

    # ---- 3. this side ----
    def client_half(self, nested):
        self._heading("Your computer", "2 of 4")
        c = ClientSetup(self.machine, self.home, say=self.say, dry_run=self.dry_run, given=flat(nested), use_defaults=True, repos_factory=self.repos_factory,
                        confirm_card=self.confirm_card, interactive=self.interactive, styled=self.ui is not None, verbose=self.verbose,
                        config_path=self.config_override, targeted=self.targeted,
                        **({"ask": self.ask} if self.ask is not None and self.ui is None else {}))
        self.client = c
        c.run_all()
        self.report += c.report

    # ---- asking permission for a change outside this tool ----
    def confirm_card(self, info):
        """Ask permission for a change outside this tool: an amber card on a terminal screen, a y/N question at a plain terminal, otherwise no (nothing is changed unasked)."""
        if self.ui is not None:
            return self.ui.protection(info)
        if self.ask is not None:
            self.say("    $ " + info["steps"][0])
            return self.ask(ui_mod.confirm_prompt(f"{info['title']}?")).strip().lower() == "y"
        return False

    # ---- 4. the server ----
    def deliver(self, nested):
        d, rev, size = deliver_source(self.ssh, self.source, self.archive, self.say, published=getattr(getattr(self.cfg, "updates", None), "source", None))
        self.ssh.send(f"cat > {d}/answers.toml", toml_out.dump(nested, full=True).encode())
        pub = self.machine.read(str(self.home / "approval" / "key.pub"))
        self.approver_sent = bool(pub and pub.strip())
        if self.approver_sent:
            self.ssh.send(f"cat > {d}/approver.pub", pub.encode())                       # a public key: it only lets the worker CHECK approvals
        self.mailbox_sent = False
        if getattr(getattr(self, "client", None), "direct", False):
            mail = self.machine.read(str(transport.for_config(self.cfg).client_key(self.cfg)) + ".pub")
            if mail and mail.strip().startswith("ssh-"):
                self.ssh.send(f"cat > {d}/mailbox-client.pub", mail.encode())             # a public key: it lets this computer into the mailbox shell and nothing else
                self.mailbox_sent = True
        self.note("release sent to the server", "ok", f"commit {rev[:9]}, {size // 1024} KB")
        return d, rev

    def _heading(self, text, step=None):
        if self.ui is not None:
            self.ui.heading(text, step)
        else:
            self.say("\n" + text)

    def server_half(self, d, rev):
        self._heading("The server", "3 of 4")
        # no bytecode: root runs this from the administrator's folder and must not leave files there that the administrator cannot remove
        base = (f"env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH={d}/src python3 -m armada.setup server --no-banner --answers {d}/answers.toml --rev {rev} --source {d}"
                + (f" --address {shlex.quote(str(self.ssh.host))}" if getattr(self.ssh, "host", None) else "")
                + (f" --approver-file {d}/approver.pub" if getattr(self, "approver_sent", False) else "") + (f" --mailbox-key-file {d}/mailbox-client.pub" if getattr(self, "mailbox_sent", False) else "") + (" --verbose" if self.verbose else ""))
        if self.dry_run:
            r = self.ssh.capture(base)
            self.say((r.stdout or "") + (r.stderr or ""))
            return
        user, host = self.ssh.user or "the administrator", self.cfg.server.host
        if self.ui is not None:
            self.ui.sudo_card(user, host)
            prompt = None             # the card above says what is asked; sudo's own prompt (newer sudo wraps a custom one in "[sudo: ...]") stays as it is
        else:
            self.say(f"  The server will ask for {user}'s sudo password, and for a yes to each protection. Only the server sees the password.\n")
            prompt = f"[sudo] password for {user}: "
        # one remote shell: ask for the password first (`sudo -v`), leave a marker, then run the setup under the sudo that is already unlocked.
        # Nothing else prints until the marker exists, so the password prompt is never interleaved with progress lines.
        marker = f"{d}/.authenticated"
        ask = f"-p {shlex.quote(prompt)} " if prompt else ""                      # (a variable, not a quote inside the f-string: Python 3.11 refuses that)
        script = f"sudo -n true 2>/dev/null || sudo {ask}-v; sudo -n true && touch {marker} && sudo {base} --apply --wait-for-keys {self.wait_for_keys}"
        remote = f"sh -c {shlex.quote(script)}"
        proc = self.ssh.popen(remote, tty=True)
        quiet = []                                                       # keys already on GitHub: said once at the end, because the server is printing at that moment and a line from here would land in the middle of its own

        def key_note(step, status, detail=""):
            if status == "present":
                quiet.append(f"{step.replace('deploy key for ', '')} ({detail})")
            else:
                self.note(step, status, detail)
        dk = keys_mod.DeployKeys(self.cfg, self.machine.run, self.machine.which, say=self.say, note=key_note)
        shown = False
        authed = False
        try:
            while proc.poll() is None:
                self._left_edge()                                  # ssh -t turns the terminal's newline handling off; what is printed here must still start at the left edge
                if not authed:
                    authed = self.ssh.capture(f"test -e {marker}", timeout=60).returncode == 0
                    if not authed:
                        self._sleep(1)
                        continue
                got = {} if getattr(getattr(self, "client", None), "direct", False) else keys_mod.published(self.ssh, self.cfg.paths.config)      # Direct has no deploy keys; the files an earlier GitHub install left behind must not start the loop (seen: "could not check the deploy keys on None/...")
                if len(got) == 2 and not dk.complete:
                    if dk.available:
                        for which, status in dk.sync(got):
                            if status not in ("added", "present"):
                                self.say(f"  ERROR     could not add the {which} deploy key: {status}")
                    elif not shown:
                        shown = True
                        self.say("\n  `gh` is not available here, so add the server's keys to GitHub yourself:")
                        for row in dk.manual_steps(got):
                            self.say("  " + row)
                self._sleep(self.poll_s)
        finally:                                               # a poll that raised (a timeout, a lost connection) must not leave the server half running unseen
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except Exception:
                    proc.kill()
        rc = proc.returncode
        if quiet:
            self._left_edge()
            self.note("deploy keys", "present", "; ".join(quiet))
        if rc == EXIT_WAITING:
            raise refuse.error("install.deploy_keys.waiting", steps=[f"Add the queue key at https://github.com/{self.cfg.github.owner}/{self.cfg.github.queue_repo}/settings/keys (leave write access OFF).",
                              f"Add the results key at https://github.com/{self.cfg.github.owner}/{self.cfg.github.results_repo}/settings/keys (tick Allow write access).",
                              "The keys themselves were printed above. Then run arm-setup install again; it continues from here."])
        if rc == 255:                                          # ssh's own code: no reply for ServerAliveInterval x ServerAliveCountMax (about a minute), or the link was cut
            raise refuse.error("install.server.connection_lost", ("Exit code", str(rc)), host=host, target=self.ssh.target)
        if rc != 0:
            raise refuse.error("install.server.stopped", ("Exit code", str(rc)))
        self.note("server setup", "done")
        self.mark("server", rev=rev)

    def reresolve_over_ipv4(self):
        """The worker's IPv6 was just switched off (the wizard's own question), so this computer must stop using the IPv6 addresses the network still remembers for its name (mDNS keeps them for a while)
        and ask again for its IPv4 one. ssh and git are told to use IPv4 only (admin.ssh.family_for); this proves a name for it exists and says which address it is. Found on a real worker, where the
        stale IPv6 addresses cost a connect timeout each, 30 seconds for every connection."""
        from ..admin.ssh import family_for
        if family_for(self.cfg) != "inet":
            return
        host, port = self.cfg.server.host, int(self.cfg.server.ssh_port)
        try:
            ip = self.resolve4(host, port)
        except OSError as e:
            self.note("connection", "failed", f"{host} has no IPv4 address on this network ({e}); the worker's IPv6 is off, so it cannot be reached by that name. Use its IPv4 address as server.host")
            return
        self.note("connection", "ok", f"this computer reaches the worker over IPv4 only now ({ip}), because its IPv6 is off")

    def hold_worker(self):
        """After a failed setup: stop the worker's job loop. Returns a plain sentence saying what is now true, or the one command to run. The setup's own sudo cannot be reused here (sudo remembers a
        password per terminal, and this is another connection), so unless sudo needs no password a person at a terminal is asked first."""
        c = self.cfg
        units = [c.unit(p) for p in ("fetch.timer", "step.timer", "registry-sync.timer", "update.timer")]
        cmd = "systemctl disable --now " + " ".join(units)
        stopped = "The worker's job loop was stopped, so it fetches and runs nothing until the setup is finished."
        try:
            if self.ssh.capture(f"sudo -n {cmd}").returncode == 0:
                self.note("worker job loop", "stopped", "the setup did not finish, so nothing is fetched or started on the worker")
                return stopped
        except Exception:
            pass
        if self.ask is not None and sys.stdin.isatty():
            answer = self.ask(ui_mod.confirm_prompt("The worker's job loop is running although its setup failed. Stop it now? (it asks for the administrator's sudo password on the worker)")).strip().lower()
            if answer in ("", "y", "yes") and self.ssh.interactive(f"sudo {cmd}") == 0:
                self.note("worker job loop", "stopped", "the setup did not finish, so nothing is fetched or started on the worker")
                return stopped
        return f"The worker's job loop may still be running: stop it with `ssh -t {self.ssh.user}@{self.ssh.host} 'sudo {cmd}'`"

    def _left_edge(self):
        try:
            if sys.stdin.isatty():
                ptyrun.keep_newline_translation(sys.stdin.fileno())
        except (ValueError, OSError):
            pass

    def cleanup(self, d):
        remove_remote_dir(self.ssh, d)

    # ---- 5. first job ----
    def first_job(self):
        self._heading("A first job", "4 of 4")
        ok = self.verify(self.cfg) if self.verify else True
        if ok:
            self.report.append(("a job went through the whole loop", "ok", ""))      # shown in the closing card, not as a stray row of its own
        else:
            self.note("a job went through the whole loop", "failed")
        if ok:
            self.mark("job")
        else:
            self.diagnose_worker()
        return ok

    def diagnose_worker(self):
        """The first job did not complete: ask the server why, so the person is not left staring at "queued". Read-only; any failure to ask is ignored."""
        if self.ssh is None or self.cfg is None:
            return
        name = self.cfg.identity.name
        try:
            r = self.ssh.capture(f"for u in fetch step; do printf '%s: ' $u; systemctl is-active {name}-$u.service; done; "
                                 f"journalctl -u {name}-fetch.service -u {name}-step.service -n 8 --no-pager -o cat 2>&1 | tail -8")
        except Exception:
            return
        text = (r.stdout or "").strip()
        if text:
            self.say("\n  What the server says about its own passes:")
            for line in text.splitlines():
                self.say("    " + line[:160])
            self.say("  More: arm-admin status")

    def wants_to_resume(self):
        """An earlier run set the server up but stopped before the first job finished. Offer to carry on from there; with nobody to ask, carry on."""
        st = self.progress()
        self.say(f"\nAn earlier install finished the server setup (release {str(st['server'].get('rev', ''))[:9]}) but did not finish the first job.")
        if self.ask is None or self.use_defaults:
            return True
        answer = self.ask("  Carry on with the first job? [Y = carry on, n = start over with your earlier answers ready] ").strip().lower()
        return answer in ("", "y", "yes")

    def run_all(self):
        if self.resumable() and self.wants_to_resume():
            return self.resume_first_job()
        nested = self.settle()
        self.client_half(nested)
        d = None
        try:
            d, rev = self.deliver(nested)
            self.server_half(d, rev)
        finally:
            self.cleanup(d)
        if not self.dry_run:
            self.reresolve_over_ipv4()
        if getattr(getattr(self, "client", None), "direct", False) and not self.dry_run:
            try:
                self.report += self.client.finish_direct()
            except SetupError as e:                                   # the worker's half is done and its timers run, but this computer cannot use it: stop the job loop, say why
                stopped = self.hold_worker()
                raise SetupError(e.title, e.why, [stopped, *e.steps])
        if not self.dry_run:
            self.first_job()
        return self.report


def default_verify(cfg, say=None, sleep=time.sleep, attempts=8, wait_s=15):
    """Send `sys-status` and wait for its result; the worker needs a minute after its first start to publish what it can run, so try a few times."""
    say = say or _sink()
    from ..admin import cli as admin_cli
    from ..client import cli as client_cli
    ok = False
    for i in range(attempts):
        client_cli.LAST_RESULT.clear()
        if client_cli.main(["submit", "sys-status", "--here", "--wait", "--timeout", "200"]) == 0:
            ok = True
            break
        last = client_cli.LAST_RESULT
        if last.get("locked") or last.get("status"):        # a real answer (locked, or the job ran and failed): trying again would only repeat it
            why = "the worker is locked" if last.get("locked") else f"the job ended with status {last['status']}"
            say(f"  Not trying again: {why}. Fix that first (arm-admin quarantine, arm-admin output <job>), then run arm-setup install again; it continues from here.")
            return False
        say(f"  (the worker is still starting; trying again, {i + 1} of {attempts})")
        sleep(wait_s)
    return ok and admin_cli.main(["check", "--worker", cfg.identity.name]) == 0       # this worker only: the install of one computer does not go and check the others
