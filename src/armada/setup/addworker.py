"""arm-setup add-worker: find a computer on your network, check that it is good enough, and set it up as ANOTHER worker, without touching anything you already have.

The flow, each step in the wizard's own style:
  1. SCAN     look at your own networks for computers that answer on the SSH port; say how many and what the network alone can tell (see `discover`)
  2. PICK     choose one (or give an address yourself)
  3. CHECK    say exactly what the deeper look will do, ask Y/N, then read the machine over SSH (read-only, see `assess`) and say whether it meets the requirements and why not if not
  4. SET UP   only if it meets them and you say yes: the ordinary install wizard for THIS one machine, its address already filled in

What makes it targeted: the new worker gets its OWN configuration file (`<name>.toml` beside your main one) and its OWN folder for clones and keys (`~/.armada/workers/<name>`). The approval key
is shared (a link to the one you already have, so one signature works everywhere); nothing else is. Your main configuration, your other workers' configurations and clones, and the commands on your
PATH are not written. After the install the files that must not change are compared with how they were before, and any difference is shown. The only thing added elsewhere is the worker's
line in `workers.toml`, which is how `arm-admin workers` and `arm-admin watch` find it.
"""
from . import refuse
import hashlib
import os
import re
import socket
import sys
import tomllib
from pathlib import Path

from .. import alias, cards, config, ui as _ui, updatecheck
from ..admin import workers as workers_mod
from ..client.view import Busy
from ..ui import GREEN, PRIMARY, RED, YELLOW
from . import assess as assess_mod, discover, toml_out, winsetup
from .server import SetupError
from ..words import plural

NAME_MAX = 24


def view(ui):
    return {"items": [], "pos": 0, "total": 1, "can_back": False, "prefill": "", "bare": True}


def ask_one(ui, ask, say, q, default="", options=(), validate=None):
    """One question in the wizard's own style: its screen on a terminal, a plain prompt anywhere else. An empty answer takes the default; a choice may be given by its number."""
    problem = None
    for _ in range(5):
        if ui is not None and q.get("select") and q.get("choices"):
            _kind, text = ui.select(q, default)                                      # a list: arrows move, Enter takes it (down is NOT "accept" here, as it is in a text question)
        elif ui is not None:
            _kind, text = ui.ask(q, default, list(options), problem=problem, shown=default, view=view(ui))
            ui.erase()
        else:
            say(f"\n{q['title']}\n  {q['why']}")
            for n, (value, desc) in enumerate(q.get("choices") or [], 1):
                say(f"    {n}  {value:<18} {desc}")
            text = ask(f"  [{default}] " if default else "  ")
        text = (text or "").strip() or default
        if q.get("choices") and text.isdigit() and 1 <= int(text) <= len(q["choices"]):
            text = q["choices"][int(text) - 1][0]
        problem = validate(text) if validate else None
        if not problem and not (q.get("required") and not text):
            return text
        problem = problem or "this one needs an answer"
    raise refuse.error("addworker.question.unanswered", problem=problem)


def yes_no(ui, ask, say, title, why, default="yes"):
    q = {"key": "worker.confirm", "title": title, "why": why, "choices": [("yes", "go on"), ("no", "stop here; nothing has been changed")], "select": True}
    return ask_one(ui, ask, say, q, default, ["yes", "no"]).lower().startswith("y")


def worker_name(label, taken):
    """A valid, unused install name from a machine's name: worker2.example -> arm2 (3 to 24 lowercase letters, digits or -, starting with a letter)."""
    base = re.sub(r"[^a-z0-9-]+", "-", (label or "worker").lower().removesuffix(".local").split(".")[0]).strip("-")
    base = base or "worker"
    if not base[0].isalpha():
        base = "w" + base
    base = (base + "-worker")[:NAME_MAX] if len(base) < 3 else base[:NAME_MAX]
    name, n = base, 2
    while name in taken:
        name = f"{base[:NAME_MAX - len(str(n)) - 1]}-{n}"
        n += 1
    return name


def paths_for(main_cfg, name):
    """(configuration file, client folder) for a new worker: beside the main configuration, and under the main client folder's workers/."""
    conf = Path(main_cfg.source).parent / f"{name}.toml" if main_cfg.source else Path("~/.config/armada").expanduser() / f"{name}.toml"
    return conf, Path(main_cfg.paths.client_home).expanduser() / "workers" / name


def broken_worker_configs(wfile):
    """[(name, file, plain-words problem, kind)] kind: missing | unreadable | invalid, for every registered worker whose configuration file is missing or is not valid TOML."""
    out = []
    for name, path in workers_mod.load_list(wfile).items():
        try:
            tomllib.loads(Path(path).expanduser().read_text())
        except FileNotFoundError:
            out.append((name, path, "is missing", "missing"))
        except OSError as e:
            out.append((name, path, f"cannot be read ({e.strerror})", "unreadable"))
        except ValueError as e:
            out.append((name, path, f"is not valid ({e})", "invalid"))
    return out


def known_workers(main_cfg, wfile):
    """(names, hosts) of the workers you already have: the main one and those in workers.toml."""
    names, hosts = {main_cfg.identity.name}, {main_cfg.server.host or ""}
    for name, path in workers_mod.load_list(wfile).items():
        names.add(name)
        try:
            raw = tomllib.loads(Path(path).expanduser().read_text())
            names.add((raw.get("identity") or {}).get("name", name))
            hosts.add((raw.get("server") or {}).get("host", ""))
        except (OSError, ValueError):
            pass
    return names, {h for h in hosts if h}


def share_approval_key(main_cfg, worker_home):
    """The new worker's folder links to your existing approval key, so what you sign for one worker is accepted by every worker (and no second key exists to confuse them)."""
    main_dir = Path(main_cfg.paths.client_home).expanduser() / "approval"
    link = Path(worker_home) / "approval"
    if main_dir.exists() and not link.exists():
        link.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(main_dir, link)
        return True
    return False


def fingerprint(paths):
    """{path: sha256 or None} of the files that must not change while another worker is added."""
    out = {}
    for p in paths:
        try:
            out[str(p)] = hashlib.sha256(Path(p).read_bytes()).hexdigest()
        except OSError:
            out[str(p)] = None
    return out


def protected_files(main_cfg, wfile, leave=None):
    """Everything of the existing installs that adding a worker must leave exactly as it is."""
    home = Path(main_cfg.paths.client_home).expanduser()
    files = [main_cfg.source, home / "queue" / ".git" / "config", home / "results" / ".git" / "config", home / "approval" / "key.pub", home / "install-answers.toml", home / "install-state.json"]
    for wname, path in workers_mod.load_list(wfile).items():
        if leave and wname == leave:                                       # the worker being set up again: its own files are the ones that change
            continue
        files.append(Path(path).expanduser())
        try:
            wh = Path((tomllib.loads(Path(path).expanduser().read_text()).get("paths") or {}).get("client_home", "")).expanduser()
            files += [wh / "queue" / ".git" / "config", wh / "results" / ".git" / "config"] if str(wh) not in ("", ".") else []
        except (OSError, ValueError):
            pass
    return [f for f in files if f]


def changed(before, after):
    return sorted(p for p in before if before[p] != after.get(p))


# ---- the cards ----------------------------------------------------------------------------------------------------------------------------------
def found_card(devices, notes, nets, card=None):
    card = card or _ui.say
    rows = [("Networks", ", ".join(f"{n.network} ({i})" for i, n in nets))] if nets else []
    mine = [d for d in devices if not d.known]
    servers = [d for d in mine if d.kind == "linux-server"]
    windows = [d for d in mine if d.kind == "windows"]
    real, soft = [d for d in devices if not d.virtual], [d for d in devices if d.virtual]
    where = (f"{len(real)} on your real network, {len(soft)} on virtual networks inside this computer (VMs and containers; other computers on your network cannot reach those)"
             if soft else "all on your real network")
    rows.append(("Found", f"{plural(len(devices), 'device')} answering on the SSH port: {where}. {len(servers)} look like Linux servers"
                 + (f", {len(windows)} greet as Windows (Special Use only, with the separate Windows release)" if windows else "")
                 + (f", {len(devices) - len(mine)} already yours" if len(devices) != len(mine) else "")))
    rows.append("\n")                                                                 # the summary line, then a blank line, then the computers
    for d in devices:
        what = d.os_hint + (f" · {d.vendor}" if d.vendor else "") + ("".join(f" · {n}" for n in d.notes)) + f" · {d.latency_ms:g} ms" + (f" · on {d.iface}, virtual" if d.virtual else f" · on {d.iface}" if d.iface else "")
        who = d.ip + (f"  {d.name}" if d.name else "")
        rows += [("COMPUTER", cards.Styled([(who, None), ("already a worker", "accent_chip")]) if d.known else who), ("", what), "\n"]            # the address and name are values; the label is a fixed word
    rows += [f"Note: {n}" for n in notes]
    rows.append("This is all the network alone can tell. Nothing was logged in to; the next steps ask before they look any deeper.")
    card("Network scan", *rows, tag="FOUND" if devices else "NONE", color=PRIMARY if devices else YELLOW, stream=sys.stderr)


def summary_card(host, user, card=None):
    card = card or _ui.say
    rows = [("Machine", host), ("Logs in as", f"{user}, with your SSH key (no password is asked or sent)")]
    rows += [("Will check", c) for c in assess_mod.CHECKS]
    rows += ["It only reads. Nothing is installed, written or changed on that computer, and nothing on this one."]
    card("Candidacy check", *rows, tag="NOTICE", color=PRIMARY, stream=sys.stderr)


def verdict_card(host, v, card=None):
    card = card or _ui.say
    icons = {"OK": "OK", "WARN": "WARN", "FAIL": "FAIL"}
    rows = [(f"{icons[s]:<4} {w}", d) for s, w, d in v.rows]
    if v.meets:
        rows.append("It meets the requirements" + (f", with {len(v.warnings)} thing{'s' if len(v.warnings) != 1 else ''} to know about." if v.warnings else "."))
        card("This computer can be a worker", ("Computer", host), *rows, tag="MEETS", color=GREEN, stream=sys.stderr)
    else:
        rows += [_ui.cards.Why(why) for s, w, why in v.failures]
        card("This computer cannot be a worker yet", ("Computer", host), *rows, tag="NOT YET", color=RED, steps=v.fixes or None, steps_label="How to fix it", stream=sys.stderr)


def windows_factory(win_installer_factory, win_runner, say, find_release, ui, allow_unverified=False):
    """The installer for a Windows worker: the one given (tests), or the real one."""
    return win_installer_factory or (lambda conf, home, name, host, user_, suggest: winsetup.WindowsInstaller(conf, home, name, host, user_, suggest, run=win_runner, say=say, find_release=find_release, styled=ui is not None, allow_unverified=allow_unverified))


def is_windows_worker(raw):
    """True when a worker's own configuration says its folders are on a Windows drive (C:/...)."""
    code = str((raw.get("paths") or {}).get("code") or "")
    return len(code) > 2 and code[1] == ":" and code[2] == "/"


def windows_worker(a, cfg, wfile, names, target, user, ui, ask, say, notice, interactive, installer_factory):
    """A computer that greets as Windows: it can be a Special Use worker. Says what the setup will and will not touch, asks, then runs the Windows installer through the same registration every worker gets."""
    notice("This is a Windows computer", ("Computer", target),
           "A Windows computer can be a Special Use worker. Setting it up will: install git and Python for it (existing ones are used), create two unprivileged accounts (one runs the worker, one only receives jobs over SSH), "
           "add one marked block for that second account to the OpenSSH server's settings, write the worker's files under C:\\ProgramData\\armada, register a task that starts the worker at boot, and send one test job.",
           "It changes nothing else, and everything it adds can be removed again. A Windows worker has no file or network isolation for jobs (it is Special Use by design).",
           tag="NOTICE", color=PRIMARY, stream=sys.stderr)
    if getattr(a, "dry_run", False):
        notice("Check only", f"Nothing was installed on {target} (this was a preview).", tag="PREVIEW", color=PRIMARY, run=f"arm-setup add-worker {target}", run_label="To set it up", stream=sys.stderr)
        return 0
    if interactive and not yes_no(ui, ask, say, "Set it up as a worker?", "The steps above are run on that Windows computer over SSH, and one test job is sent. Say no and nothing happens."):
        notice("Stopped", f"Nothing was installed on {target}.", tag="STOPPED", color=YELLOW, stream=sys.stderr)
        return 0
    name_default = a.worker_name or worker_name("win", names)
    taken = lambda n: None if n not in names and config.NAME_RE.match(n) else ("that name is already a worker" if n in names else "3 to 24 lowercase letters, digits or -, starting with a letter")      # noqa: E731
    name = a.worker_name or (ask_one(ui, ask, say, {"key": "worker.name", "title": "What should this worker be called?", "why": "Its install name, its configuration file and its folder on this computer are named after it. It must differ from your other workers.",
                                                      "examples": [name_default], "required": True}, name_default, (), validate=taken) if interactive else name_default)
    if taken(name):
        raise refuse.error("worker.name.taken", steps=[f"Choose another with --worker-name, for example --worker-name {worker_name(name, names)}"], reason=taken(name))
    conf, home = paths_for(cfg, name)
    return install_worker(cfg, wfile, installer_factory, ui, notice, conf, home, name, target, user, ask=ask, interactive=interactive)


# ---- the flow ------------------------------------------------------------------------------------------------------------------------------------
def reachable_name(facts, ip, resolve=None):
    """The name to install with: the machine's own hostname + .local when that resolves to the same address (it survives a new DHCP lease), else the address."""
    resolve = resolve or (lambda n: socket.gethostbyname(n))
    hn = (facts or {}).get("HOSTNAME", "").strip()
    if hn:
        for cand in (f"{hn}.local", hn):
            try:
                if resolve(cand) == ip:
                    return cand
            except OSError:
                continue
    return ip


def existing_worker(target, wfile):
    """(name, configuration file, its settings) of the worker in workers.toml whose address is `target`, or None (the main worker, or nothing)."""
    for entry, path in workers_mod.load_list(wfile).items():
        try:
            raw = tomllib.loads(Path(path).expanduser().read_text())
        except (OSError, ValueError):
            continue
        if (raw.get("server") or {}).get("host") == target:
            return (raw.get("identity") or {}).get("name") or entry, Path(path).expanduser(), raw
    return None


MAIN = object()           # what run() returns when the computer you picked is the first install: the caller carries on with the ordinary install for it


def find_worker(cfg, wfile, key):
    """The worker you mean by `key` (its install name, its address, or the name its configuration is listed under): (MAIN, None) for the first install, ("extra", (name, file, settings)) for one in
    workers.toml, or None."""
    from .. import alias
    key = alias.resolve(key, [cfg.identity.name, *workers_mod.load_list(wfile)])                      # an alias means its worker
    if key in (cfg.identity.name, cfg.server.host):
        return MAIN, None
    for entry, path in workers_mod.load_list(wfile).items():
        try:
            raw = tomllib.loads(Path(path).expanduser().read_text())
        except (OSError, ValueError):
            continue
        if key in (entry, (raw.get("identity") or {}).get("name"), (raw.get("server") or {}).get("host")):
            return "extra", ((raw.get("identity") or {}).get("name") or entry, Path(path).expanduser(), raw)
    return None


def scan_for(hosts, ui, ask, say, notice, interactive, scan=None, resolve=None, networks=None, command="add-worker", banner=None, busy=None):
    """Look at the network and let the person pick a computer. Returns (address, None) or (None, exit code). `hosts`: the addresses of the workers you already have (listed as such)."""
    nets = (networks or discover.local_networks)()
    where = ", ".join(str(n.network) for _, n in nets) or "nothing"
    if banner and ui is not None:                                                 # the header comes first: before anything else is asked (the old first question drew it)
        ui.banner(banner, unless_shown=True)                                       # `run` may have drawn it already (an install on a computer that has a configuration): once per run
    notice("Scan your network?", ("Looks at", where), ("How", "tries the SSH port on each address there, and reads this computer's list of neighbours; it does not log in to anything"),
           ("Changes", "nothing on this computer or on any other; no password is asked or sent"), ("Takes", "a few seconds, longer on a large network"),
           f"It finds the computers you can pick from. If you would rather not scan, say no and give the address yourself: arm-setup {command} box.example",
           tag="NOTICE", color=PRIMARY, framed=True, stream=sys.stderr)
    if interactive and ask(_ui.confirm_prompt("Scan the networks above?")).strip().lower() not in ("y", "yes"):          # the person may not want it: nothing has happened yet
        notice("Not scanned", f"Nothing was done. Give the address of the computer instead: arm-setup {command} box.example", tag="STOPPED", color=YELLOW, stream=sys.stderr)
        return None, 1
    lookup, known_addrs = resolve or socket.gethostbyname, set(hosts)
    configured = {h: h for h in hosts}
    for h in hosts:                                                                    # a worker you have by name is recognised by its address too
        try:
            configured[lookup(h)] = h
            known_addrs.add(lookup(h))
        except OSError:
            pass
    with (busy or Busy)(f"SCANNING the SSH port on {where}", YELLOW):                 # a yellow chip and a timer while it runs, like a waiting job
        devices, notes = (scan or discover.scan)(nets, known=known_addrs)
    found_card(devices, notes, nets, notice)
    if not [d for d in devices if not d.known] and not interactive:
        return None, 1
    if not devices:
        notice("Nothing to pick from", "No computer on your networks answers on the SSH port.", steps=["Check that the machine is on, on the same network, and that its SSH server runs (systemctl status ssh).",
               f"Or give its address yourself: arm-setup {command} box.example"], steps_label="What to try", tag="STOPPED", color=YELLOW, stream=sys.stderr)
        return None, 1
    if not interactive:
        notice("Say which computer", "Pass its address to choose without questions.", tag="NEXT", color=YELLOW, run=f"arm-setup {command} <address> --yes", stream=sys.stderr)
        return None, 1
    return choose_device(ui, ask, say, devices, configured=configured), None


def rerun(a, cfg, wfile, ex, target, ui, ask, say, notice, installer_factory, interactive, win_factory=None):
    """A worker you already added is set up AGAIN: the current release is sent to it, its protections and connection are checked and repaired, and a first job proves it works, using ITS OWN
    configuration and folder (the plain installer would read the first install's). Everything else stays as it is."""
    name, conf, raw = ex
    user = a.user or (raw.get("server") or {}).get("admin_user") or cfg.server.admin_user or os.environ.get("USER", "")
    home = Path((raw.get("paths") or {}).get("client_home") or paths_for(cfg, name)[1]).expanduser()
    windows = is_windows_worker(raw)
    if windows:
        installer_factory = win_factory or installer_factory                  # a Windows worker is set up again with the Windows steps (every one idempotent), never the Linux installer
    notice("That computer is already a worker: set it up again", ("Worker", alias.show(name)), ("Machine", f"{user}@{target}"), ("Its configuration", str(conf)),
           "This runs every Windows setup step again (tools, accounts, release, mailbox, the worker's files and its start task: each only changes what is not already right) and sends a first job. Your other workers and your first install are not touched." if windows else
           "This sends it the current release, checks and repairs its protections and the connection, and sends a first job. Your other workers, your first install and the commands on your PATH are not touched.",
           tag="AGAIN", color=PRIMARY, stream=sys.stderr)
    if getattr(a, "dry_run", False):                                      # a preview changes nothing: it said what would happen and stops (found on a real worker: --dry-run went on to connect and run the wizard)
        notice("Preview only", f"{name} would be set up again as described above. Nothing was connected to or changed.", tag="PREVIEW", color=PRIMARY, run=f"arm-setup install --worker {name}", run_label="To do it", stream=sys.stderr)
        return 0
    if interactive and not yes_no(ui, ask, say, f"Set {name} up again?", "The Windows setup steps run again for this one worker. Nothing already right is changed." if windows else "The install wizard runs for this one worker with its own answers filled in. It asks for the sudo password on that computer."):
        notice("Stopped", "Nothing was changed.", tag="STOPPED", color=YELLOW, stream=sys.stderr)
        return 1
    kind = dict(kv.split("=", 1) for kv in (getattr(a, "set", None) or []) if "=" in kv).get("transport.kind") or (raw.get("transport") or {}).get("kind")      # --set transport.kind=github is how a worker is moved back
    if windows and kind and kind != "direct":
        raise refuse.error("addworker.windows.direct_only", ("Worker", name), steps=[f"Run: arm-setup install --worker {name}  (without --set transport.kind)"])
    return install_worker(cfg, wfile, installer_factory, ui, notice, conf, home, name, target, user, again=True, extra={"transport.kind": kind} if kind else None)      # its own connection, not the first install's


def choose_device(ui, ask, say, devices, user_given=None, configured=None):
    """Pick one of the found devices (or give an address). Returns the address. Computers that are already your workers are listed after the new ones, to set up again (the choice is the name
    they are configured under, which sends it down that route); the default is the first new computer, or, when there is none, the way to type another."""
    configured = configured or {}

    def line(d):
        return (d.name + " · " if d.name else "") + d.os_hint + (f" · {d.vendor}" if d.vendor else "") + ("".join(f" · {n}" for n in d.notes)) + (" · virtual network inside this computer" if d.virtual else "")
    fresh = [d for d in devices if not d.known]
    choices = [(d.ip, line(d)) for d in fresh]
    choices += [(configured.get(d.ip) or configured.get(d.name) or d.ip, "already a worker: set it up again · " + line(d)) for d in devices if d.known]
    choices.append(("other", "none of these: type an address or name yourself"))
    default = choices[0][0] if fresh else "other"
    q = {"key": "worker.device", "title": "Which computer should become a worker?", "why": "The list is what answered on your network, likely Linux servers first. Picking one does not change it: a short check comes next, and asks first.",
         "choices": choices, "required": True, "select": True}
    pick = ask_one(ui, ask, say, q, default, [v for v, _ in choices])
    if pick == "other":
        pick = ask_one(ui, ask, say, {"key": "worker.address", "title": "What is its name or address?", "why": "A name such as box.example or an address such as 198.51.100.50.", "examples": ["worker2.example", "198.51.100.50"], "required": True},
                       "", ())
    return pick


def run(a, host, ask, ssh_factory, say, *, ui=None, installer_factory=None, scan=None, assess=None, resolve=None, notice=None, interactive=None, networks=None, command="add-worker", win_runner=None, find_release=None, win_installer_factory=None):
    """arm-setup add-worker [ADDRESS] [--user U] [--worker-name N] [--yes]. Returns the exit code."""
    notice = notice or (lambda *x, **k: _ui.say(*x, **k))
    if ui is not None and interactive is not False and command in ("install", "add-worker"):         # the header comes before anything else, however the computer is chosen (an address skips the scan that used to draw it)
        ui.banner("install" if command == "install" else "add worker", unless_shown=True)
    cfg = config.load()
    if not cfg.source:
        notice("Set up your first worker first", "add-worker adds ANOTHER worker, and there is no configuration on this computer yet.", tag="ERROR", color=RED, run="arm-setup install")
        return 2
    wfile = Path(cfg.source).parent / "workers.toml"
    broken = broken_worker_configs(wfile)
    named = getattr(a, "worker", None)
    mine = [x for x in broken if x[0] == named] if named else broken          # naming a worker: only ITS file matters; another worker's broken file is no reason to refuse (seen: arm3's file was gone and
    others = [x for x in broken if x not in mine]                              # `arm-setup install --worker armada` refused, about arm3)
    if mine:                                                  # a worker whose file cannot be read cannot be compared with, or left alone: say which and why, do not guess (seen: a duplicated section made one invisible and the machine was treated as new)
        gone = all(x[3] == "missing" for x in mine)
        names_ = ", ".join(x[0] for x in mine)
        notice("A worker's configuration file is missing" if gone else "A worker's configuration file cannot be read", *cards.named([(n, f"{p}: {e}") for n, p, e, _kind in mine]),
               "It is listed as one of your workers, but its file is gone (deleted or moved)." if gone else "Adding or setting up a worker must leave the others exactly as they are, and that cannot be checked while a file is unreadable.",
               steps=([f"Put the file back if you have a copy, or stop listing {names_}: arm-admin workers remove {mine[0][0]} (the computer itself is not touched).",
                       "Then set the computer up again: arm-setup install <its address>"] if gone else
                      [f"Open {mine[0][1]} and fix the line the message names (a section such as [network] may appear only once), or put back a copy you saved.", "Then run the same command again."]),
               steps_label="How to fix it", tag="ERROR", color=RED, stream=sys.stderr)
        return 2
    if others:                                                # not blocking: left out, and said so once
        notice("A worker is left out", *cards.named([(n, f"{p}: {e}") for n, p, e, _kind in others]), "Its configuration file cannot be read, so it is left out of this. Nothing about it is changed.",
               steps=[f"arm-admin workers remove {others[0][0]} stops listing it, or put its file back."], steps_label="When you want it back", tag="NOTE", color=YELLOW, stream=sys.stderr)
    names, hosts = known_workers(cfg, wfile)
    if interactive is None:
        interactive = not a.yes and (ui is not None or sys.stdin.isatty())
    target = a.name or None                                                           # the positional word: an address or name to skip the scan
    if getattr(a, "worker", None):                                                    # named: no scan, no question about which
        found = find_worker(cfg, wfile, a.worker)
        if found is None:
            notice("That is not one of your workers", ("Name", a.worker), f"Your workers: {', '.join(sorted(names))}.", steps=["arm-admin workers lists them with their addresses."], steps_label="What to try", tag="ERROR", color=RED, stream=sys.stderr)
            return 2
        if found[0] is MAIN:
            return MAIN
        return rerun(a, cfg, wfile, found[1], found[1][2].get("server", {}).get("host") or a.worker, ui, ask, say, notice, installer_factory, interactive,
                     windows_factory(win_installer_factory, win_runner, say, find_release, ui, getattr(a, "allow_unverified", False)))
    if not target:
        target, code = scan_for(hosts, ui, ask, say, notice, interactive, scan=scan, resolve=resolve, networks=networks, command=command, banner="install" if command == "install" else "add worker")
        if target is None:
            return code
    if target in hosts:
        ex = existing_worker(target, wfile)
        if ex is not None:
            return rerun(a, cfg, wfile, ex, target, ui, ask, say, notice, installer_factory, interactive, windows_factory(win_installer_factory, win_runner, say, find_release, ui, getattr(a, "allow_unverified", False)))
        if command == "install" and target == cfg.server.host:
            return MAIN
        notice("That computer is already one of your workers", f"{target} is in your configuration. To set it up again: arm-setup install --worker NAME; to see it: arm-admin workers.", tag="NOTE", color=YELLOW, run="arm-admin workers", stream=sys.stderr)
        return 0
    default_user = a.user or cfg.server.admin_user or os.environ.get("USER", "")
    user = a.user or (ask_one(ui, ask, say, {"key": "worker.user", "title": "Which account should it log in as on that computer?", "why": "The account with SSH key login and sudo rights that you would use to administer it.",
                                            "examples": [default_user], "required": True}, default_user, ()) if interactive else default_user)
    summary_card(target, user, notice)
    if interactive and not yes_no(ui, ask, say, "Run this check now?", "It only reads, as described above. Say no and nothing happens."):
        notice("Stopped", "Nothing was checked and nothing was changed.", tag="STOPPED", color=YELLOW, stream=sys.stderr)
        return 1
    v = (assess or assess_mod.assess)(target, user, int(getattr(a, "port", 22) or 22))
    if v.windows:
        return windows_worker(a, cfg, wfile, names, target, user, ui, ask, say, notice, interactive, windows_factory(win_installer_factory, win_runner, say, find_release, ui, getattr(a, "allow_unverified", False)))
    verdict_card(target, v, notice)
    if not v.meets:
        return 1
    if getattr(a, "dry_run", False):
        notice("Check only", f"{target} can be a worker. Nothing was installed or changed (this was a preview).", tag="PREVIEW", color=PRIMARY, run=f"arm-setup add-worker {target}", run_label="To set it up", stream=sys.stderr)
        return 0
    if interactive and not yes_no(ui, ask, say, "Set it up as a worker?", "The install wizard runs for this one computer, with its address filled in. Your other installs are not touched."):
        notice("Stopped", f"{target} was checked and can be a worker. Run arm-setup add-worker {target} when you want it.", tag="STOPPED", color=YELLOW, stream=sys.stderr)
        return 0
    is_ip = bool(re.match(r"^\d+\.\d+\.\d+\.\d+$", target))
    server_host = reachable_name(v.facts, target, resolve) if is_ip else target                 # an address found by the scan is installed by the machine's own .local name when that resolves to it
    name_default = a.worker_name or worker_name(v.facts.get("HOSTNAME") or target, names)
    taken = lambda n: None if n not in names and config.NAME_RE.match(n) else ("that name is already a worker" if n in names else "3 to 24 lowercase letters, digits or -, starting with a letter")      # noqa: E731
    name = a.worker_name or (ask_one(ui, ask, say, {"key": "worker.name", "title": "What should this worker be called?", "why": "Its install name, its configuration file and its folder on this computer are named after it. It must differ from your other workers.",
                                            "examples": [name_default], "required": True}, name_default, (), validate=taken) if interactive else name_default)
    if taken(name):
        raise refuse.error("worker.name.taken", steps=[f"Choose another with --worker-name, for example --worker-name {worker_name(name, names)}"], reason=taken(name))
    conf, home = paths_for(cfg, name)
    return install_worker(cfg, wfile, installer_factory, ui, notice, conf, home, name, server_host, user, ask=ask, interactive=interactive)


def fleet_names(main_cfg, name, again):
    """The suggested repository names of a NEW worker: `<main install name>-<worker>-queue` and `-results`, so a fleet sorts together on GitHub and no two workers can be given the same pair by default.
    A worker set up again keeps the names it already has (its own answers win over any suggestion)."""
    if again:                                                          # (a Direct first worker records no GitHub account, so the account is not a condition: only the transport the new worker is given uses these)
        return {}
    stem = name if name.startswith(main_cfg.identity.name) else f"{main_cfg.identity.name}-{name}"
    return {"github.queue_repo": f"{stem}-queue", "github.results_repo": f"{stem}-results"}


def install_worker(cfg, wfile, installer_factory, ui, notice, conf, home, name, server_host, user, again=False, extra=None, ask=None, interactive=False):
    """Run the installer for ONE worker with its own configuration and folder, prove nothing of the others changed, and register it. `again`: the worker already exists and is being set up again
    (its own files are of course allowed to change; everything else is not)."""
    before = fingerprint(protected_files(cfg, wfile, leave=name if again else None))
    share_approval_key(cfg, home)
    suggest = {"identity.name": name, "server.host": server_host, "server.admin_user": user, "paths.client_home": str(home), **fleet_names(cfg, name, again), **(extra or {})}
    old_env = os.environ.get("ARM_CONFIG")
    os.environ["ARM_CONFIG"] = str(conf)                                                         # the first job and every command the install runs read THIS worker's configuration
    try:
        inst = installer_factory(conf, home, name, server_host, user, suggest)
        screen = ui
        if screen is not None:
            screen.banner(f"add {name}", unless_shown=True)
        with (screen.session() if screen is not None else _nullcontext()):
            try:
                report = inst.run_all()
            except SetupError as e:
                if ("Code", "win.first_job.failed") in e.facts:          # the worker is set up on its computer: list it here too, so arm-admin check and status can say what is wrong with it (nothing is left half-registered)
                    workers_mod.add(wfile, name, str(conf))
                raise
    finally:
        if old_env is None:
            os.environ.pop("ARM_CONFIG", None)
        else:
            os.environ["ARM_CONFIG"] = old_env
    after = fingerprint(protected_files(cfg, wfile, leave=name if again else None))
    touched = changed(before, after)
    if touched:
        notice("Something of your existing installs changed", *[("Changed", p) for p in touched], "Adding a worker must not do that. Nothing was undone; check these files.", tag="WARNING", color=RED, stream=sys.stderr)
    if any(r[1] == "failed" for r in report):
        notice("A worker was set up but its first job did not come back", ("Worker", alias.show(name)), "Run arm-admin check and arm-admin status for it.", tag="WARNING", color=YELLOW, stream=sys.stderr)
    workers_mod.add(wfile, name, str(conf))
    if interactive and not again and ask:
        offer_alias(name, ask, notice, [name, *workers_mod.load_list(wfile)])
        offer_dedication(name, ask, notice)
    notice("The worker is set up again" if again else "A new worker is ready", ("Worker", alias.show(name)), ("Machine", f"{user}@{server_host}"), ("Configuration", str(conf)), ("Your other installs", "unchanged" if not touched else "see the warning above"),
           tag="DONE", color=GREEN, run_label="See all your workers", run=["arm-admin workers", "arm-admin watch"], stream=sys.stderr)
    return 1 if touched else 0


def offer_alias(name, ask, notice, names):
    """A new worker can be given a short name for the arm- commands right away (kept on this computer only): the next arm1, arm2, ... Enter accepts it, a name of your own replaces it, - skips."""
    default = alias.next_default(names)
    answer = ask(f"  Name for {name} in the arm- commands (kept on this computer only) [{default}; Enter accepts, - skips]: ").strip()
    if answer == "-":
        return
    chosen = answer or default
    problem = alias.check(chosen, name, names)
    if problem:
        notice("That name cannot be used", ("Name", chosen), problem, "Nothing was named. Later: arm-admin workers rename " + name + " <name>", tag="NOTE", color=_ui.YELLOW, stream=sys.stderr)
        return
    aliases, show_real = alias.load()
    aliases[name] = chosen
    alias.save(aliases, show_real)
    notice("The new worker has a name here", ("Worker", alias.show(name)), ("File", str(alias.path())), "Only this computer knows the name; the worker and its hostname are unchanged.", tag="DONE", color=_ui.GREEN, stream=sys.stderr)


def offer_dedication(name, ask, notice):
    """Right after a new worker exists is when the person knows what it is for: offer to dedicate commands to it (the same setting `arm-admin workers use` writes to ~/.armada.toml). Default no."""
    from ..client import here
    if ask(_ui.confirm_prompt(f"Should some commands always go to {name}?")).strip().lower() not in ("y", "yes"):
        return
    raw = ask("  Which commands (job class names, separated by spaces or commas)? ").replace(",", " ").split()
    names = [c for c in raw if here.NAME.match(c)]
    if not names:
        notice("No commands were named", f"Nothing was dedicated. Later: arm-admin workers use {name} --command <class>", tag="NOTE", color=_ui.YELLOW, stream=sys.stderr)
        return
    pins = here.global_pins()
    pins.commands.update({c: name for c in names})
    here.save(pins)
    notice("Commands dedicated to a worker", ("Worker", alias.show(name)), *[("Command" if i == 0 else "", c) for i, c in enumerate(names)], ("File", str(pins.path)), "It still takes other work.", tag="PINNED", color=_ui.GREEN,
           run_label="See or change it", run=["arm-admin workers use"], stream=sys.stderr)


class _nullcontext:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
