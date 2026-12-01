"""The questions, in plain words, and the engine that turns answers into a validated configuration.

Each question maps to one setting in the schema, so its check is the schema's own check: the wizard can never write a value the loader
would refuse. Three ways to answer: a person at a terminal, an answers file (--answers), or defaults (--yes). Anything with no default
that nobody answered is reported by name, never guessed.
"""
import re

from .. import config, transport
from .report import sink as _sink

_Q = lambda key, title, why, **kw: dict(key=key, title=title, why=why, **kw)      # noqa: E731

YES_NO = [("yes", "Do it."), ("no", "Do not.")]

# Every question says what it is, why it exists, what could go wrong, and shows its choices or examples on a row of their own.
#   half     which half of the wizard asks it ('both' asks in either)
#   advanced asked only with --advanced (or from the review screen); otherwise the default (or what was detected) is used
#   risk     what could go wrong if it is answered badly
#   choices  [(value, what it means)] for a fixed set of answers; examples  [text] for free text
QUESTIONS = [
    _Q("server.host", "What is the server's name or address?",
       "This is the always-on computer that will run your jobs. Your computer reaches it over SSH, using the key you have already installed there.",
       risk="A wrong address only fails the connection check; nothing is changed. Use a name or address you can already SSH to.",
       examples=["worker.example", "192.0.2.10"], half="client", required=True),
    _Q("server.admin_user", "Which account on the server is yours?",
       "The account you log in with. It must already exist and have your SSH key. Its sudo password is what protects every change, so a stolen SSH key alone cannot change the server.",
       risk="This account is never locked or removed, but the wizard needs it to have sudo rights.",
       examples=["admin", "ubuntu", "pi"], half="both", required=True),
    _Q("transport.kind", "How should your computer and the worker pass jobs?",
       "Jobs and results travel through two private git repositories. The choice is where those live and who connects to whom. It changes how fast a job is picked up and how much of your network is exposed.",
       risk="You can move an existing install to another method later (arm-setup transport). Nothing is exposed until the install finishes.", half="both"),
    _Q("github.owner", "What is your GitHub username?",
       "This is your GitHub account, not the login on the server. Two private repositories are created under it: one for the jobs you send and one for the results. They are the mailbox between your computer and the server. An organisation name works too.",
       risk="Both are created private and nothing is ever pushed publicly. It needs your signed-in `gh` command; without it you create the repositories by hand.",
       examples=["your-username", "your-organisation"], half="both", required=True, when=lambda a: a.get("transport.kind", "github") == "github"),
    _Q("hardware.profile", "What kind of computer is the server?",
       "This decides how much work the server takes on at once, and when it makes new jobs wait because it is busy or running hot. The choice below was suggested from what the server reported about itself, so it is usually right: change it only if it does not describe the computer you are setting up as the server.",
       risk="Picking bigger than the machine really is makes jobs slow and the fans loud; picking smaller only makes jobs wait their turn. Either is easy to change later in armada.toml.", half="server"),
    _Q("isolation.purpose", "What is this computer used for?",
       "This chooses which protections are the default. A computer only for armada gets every protection offered. A shared one (other people or services use it too) is offered only the protections that affect armada's own jobs, because the others change the whole machine for everyone. A Special Use computer (for example a tools box) also lets jobs use tools that already exist on it.",
       risk="You can change it later in armada.toml. Nothing here weakens the approval of jobs: it only decides which whole-machine protections are the default and whether tool folders may be shown to jobs.", half="server"),
    _Q("isolation.tool_roots", "Which folders hold the tools jobs may use?",
       "Folders of tools that already exist on this computer. A class names the ones it needs, each inside one of these, and they are shown to jobs read-only, so nothing is reinstalled into the locked-down worker account. You can list several, separated by commas.",
       risk="Every folder listed is a place jobs of the classes that name it can read and run programs from. List only the folders you mean.",
       examples=["/opt/tools", "/opt/tools, /srv/pentest"], half="server", when=lambda a: a.get("isolation.purpose") == "special-use"),
    _Q("network.ipv6", "Should the server use IPv6?",
       "IPv6 is the newer kind of network address. Many home networks never need it to reach the server, and switching it off leaves less to attack.",
       risk="Turning it off applies to the whole machine and lasts across restarts (a system settings file). If you reach the server over IPv6, choose enabled.", half="server", advanced=True),      # the default (keep IPv6) is right for almost everyone: the short first pass stays at eight questions
    _Q("alerts.kind", "Where should security alerts go?",
       "A short alert is sent when a result is withheld and when the worker locks itself down, with reminders while it stays locked, so a quiet phone never means all is well.",
       risk="With none, a security event is only visible if you look (arm-admin status). The worker locks itself down either way.", half="server"),
    _Q("alerts.url", "What is the alert address?",
       "Paste it. It is hidden as you type (shown as dots) because anyone who learns a private topic name can read your alerts.",
       risk="Use a long, random topic name. Access tokens never go here; they belong in secrets.env.",
       examples=["https://ntfy.sh/your-long-random-topic"], half="server", when=lambda a: a.get("alerts.kind", "none") != "none"),
    # ---- advanced: the defaults are right for almost everyone ----
    _Q("identity.name", "What should this install be called?",
       "Everything is named after it: the services and folders on the server (armada-step, /opt/armada, ...); the commands are always arm-worker and arm-update. Two installs on one machine need different names.",
       risk="It is baked into many file names, so changing it later means reinstalling.", examples=["armada", "arm-lab"], half="both", advanced=True),
    _Q("server.ssh_port", "Which port does SSH listen on?", "The port your computer uses to reach the server, and the one the firewall keeps open.",
       risk="A wrong port fails the connection check; nothing is changed.", examples=["22", "2222"], half="both", advanced=True),
    _Q("server.worker_user", "What should the account that runs jobs be called?",
       "Created for you with no sudo and no login shell, so nothing a job does can reach your own account.",
       risk="Never your own account: the wizard refuses a name that is the admin account.", examples=["armworker", "armada"], half="server", advanced=True),
    _Q("github.queue_repo", "What should the private repository that holds your jobs be called?",
       "Created private. The server gets a read-only key to it, so it can fetch jobs but never change or delete them.",
       risk="A name that already exists is reused as it is, so pick an empty one.", examples=["armada-queue"], half="both", advanced=True, when=lambda a: a.get("transport.kind", "github") == "github"),
    _Q("github.results_repo", "What should the private repository that holds the results be called?",
       "Created private. The server gets a write key to it so it can publish results.",
       risk="A key that can write can also rewrite history, so results are always treated as data, never as instructions.", examples=["armada-results"], half="both", advanced=True, when=lambda a: a.get("transport.kind", "github") == "github"),
    _Q("updates.source", "Where do software updates come from?",
       "The address of the project repository (or your fork) the server installs releases from. Only commits on its main branch can be installed, and only when you run `arm-admin apply`.",
       risk="Point it at a fork you do not control and you will be offered whatever it contains. Every update is shown to you before it is installed.",
       examples=["https://github.com/your-username/armada.git"], half="both", advanced=True),
    _Q("updates.mode", "How should updates be installed?", "Either way, nothing is installed that is not on the project's main branch.",
       risk="signed-tags installs without asking, but only a release tag signed by a key you listed on the server.", half="server", advanced=True),
    _Q("network.lan_deny_out", "Stop the server from starting connections to your other devices?",
       "If the server were ever compromised, it could not reach your other computers, only the internet. Strongly recommended.",
       risk="Answer no only if jobs must reach something on your home network, and then prefer an exception in the next question.", half="server", advanced=True),
    _Q("network.lan_allow_out", "Which parts of your network may it still reach?",
       "Networks the firewall lets the server reach in spite of the rule above, for example a local package mirror. Leave empty for none.",
       risk="Every network listed here is a place a compromised server could reach. Keep it as small as you can.",
       examples=["192.0.2.0/24", "198.51.100.5/32", "(empty for none)"], half="server", when=lambda a: a.get("network.lan_deny_out", True), advanced=True),
    _Q("network.dns_servers", "Which DNS servers may it use on your network?",
       "Leave empty to use your router, which is found automatically. Set it if your DNS server is another machine.",
       risk="Too few and name lookups fail; the setup checks it can still resolve names before it enables the firewall.",
       examples=["192.0.2.53", "(empty for the router)"], half="server", when=lambda a: a.get("network.lan_deny_out", True), advanced=True),
    _Q("network.ssh_from", "Which networks may connect to the server over SSH?",
       "The firewall only lets these networks in. The default is every private range; narrow it to your own network if you can.",
       risk="The connection you are using must be inside it, or the firewall step refuses to run (so you cannot lock yourself out this way).",
       examples=["10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16", "192.0.2.0/24"], half="server", advanced=True),
    _Q("access.sudo", "Which admin commands may run without a password?",
       "Everything that changes something (approve, cancel, kill, unlock, install) always asks for your sudo password. This is only about the commands that read.",
       risk="With readonly-nopasswd, anyone using your admin account can read job details without the password, but cannot change anything.", half="server", advanced=True),
]
# What each choice means, in the order shown. A question with choices lists them numbered: type the name, the number, or part of the name and press Tab.
CHOICES = {
    "hardware.profile": [("old-laptop", "An older or low-power computer: a laptop from around 2015 or earlier, a Raspberry Pi, or anything with 2 or 4 processor cores and 4 GB of memory or less. It takes on one or two jobs at a time and eases off early so it stays cool."),
                         ("small-server", "A mini PC, a small home server or a recent laptop: roughly 2018 to today, a 4 to 8 core processor (an Intel Core i3 or i5, a Ryzen 3 or 5, an Apple M1 Mac mini) and 8 to 16 GB of memory. A good middle choice."),
                         ("workstation", "A desktop or workstation from about 2018 or newer, built for heavy work: a 6 or more core processor (a Core i7 or i9, a Ryzen 7 or 9, a Xeon) and 16 GB of memory or more, with proper cooling. It takes on several jobs at once."),
                         ("virtual-machine", "A virtual machine of its own, made to offload one project's tests and builds: today's project gets one environment, tomorrow's gets another, each on its own machine so nothing is shared between them. "
                                             "It is yours alone, so it may run busier than a computer someone also uses, and it reports no temperature, so heat is left to the machine it runs on."),
                         ("custom", "Not sure, or none of these fit. Starts like small-server; you then set the exact limits yourself in armada.toml.")],
    "isolation.purpose": [("armada-only", "Only for armada. Every protection is offered, as before."),
                          ("shared", "Shared with other uses: other people or services use this computer too. Only the protections that affect armada's own jobs are the default; the ones that change the whole machine are left for you to add."),
                          ("special-use", "Special Use, for example a penetration tester's tools box. Like shared, and jobs may use tool folders that already exist on it, shown read-only (isolation mode relaxed). Network access stays a choice of each class.")],
    "network.ipv6": [("enabled", "Keep IPv6. The firewall blocks the private (unique-local) range so jobs cannot reach your devices that way."),
                     ("disabled", "Turn IPv6 off on the server. Less to attack and nothing extra to firewall. Choose this if nothing needs IPv6 to reach it.")],
    "access.sudo": [("readonly-nopasswd", "status, show, review, quarantine and output work without a password."),
                    ("password", "Every admin command asks for your sudo password, even the ones that only read.")],
    "transport.kind": [(t.kind, f"{t.label}. Gains: {t.gain} Gives up: {t.cost}") for t in (transport.TRANSPORTS["direct"], transport.TRANSPORTS["github"])],
    "alerts.kind": [("none", "No push alerts. Security events are only in the log and in `arm-admin status`."),
                    ("ntfy", "A push notification to your phone through ntfy (ntfy.sh or your own server)."),
                    ("webhook", "A short message posted to any https address you choose.")],
    "updates.mode": [("manual", "You install updates yourself with `arm-admin apply`, after reading what changes."),
                     ("signed-tags", "The server installs a new release by itself, but only a release tag signed by a key you trust.")],
    "network.lan_deny_out": [("yes", "Block it. The server can reach the internet but not your other devices."),
                             ("no", "Allow it. A compromised server could reach everything on your network.")],
}
LABELS = {"transport.kind": "Connection", "identity.name": "Install name", "server.host": "Server address", "server.admin_user": "Admin account", "server.worker_user": "Worker account", "server.ssh_port": "SSH port",
          "github.owner": "GitHub account", "github.queue_repo": "Queue repository", "github.results_repo": "Results repository", "updates.source": "Release source",
          "updates.mode": "Updates", "hardware.profile": "Machine", "isolation.purpose": "Used for", "isolation.tool_roots": "Tool folders", "network.ipv6": "IPv6", "network.lan_deny_out": "Keep it off your LAN",
          "network.lan_allow_out": "LAN exceptions", "network.dns_servers": "DNS servers", "network.ssh_from": "SSH allowed from", "access.sudo": "Passwordless commands",
          "alerts.kind": "Alerts", "alerts.url": "Alert address"}
for _q in QUESTIONS:
    _q["label"] = LABELS.get(_q["key"], _q["key"].partition(".")[2].replace("_", " ").capitalize())
    _q["secret"] = _q["key"] == "alerts.url"          # a private topic address: typed hidden (as dots) and shown as "set"
    _q["choices"] = CHOICES.get(_q["key"])
    _q.setdefault("advanced", False)
    _q.setdefault("risk", "")
    _q.setdefault("examples", [])
BY_KEY = {q["key"]: q for q in QUESTIONS}


class WizardError(Exception):
    def __init__(self, problems):
        super().__init__("; ".join(problems))
        self.problems = problems


def kind_of(key):
    section, _, name = key.partition(".")
    default, check, _doc = config.SCHEMA[section][name]
    return getattr(check, "kind", "list" if isinstance(default, list) else "int" if isinstance(default, int) and not isinstance(default, bool) else "str")


def options_of(key):
    """The allowed words for an enum setting, found by trying the schema's own check against the likely ones; None if it is not an enum."""
    section, _, name = key.partition(".")
    check = config.SCHEMA[section][name][1]
    cells = getattr(check, "__closure__", None) or []
    for c in cells:
        v = c.cell_contents
        if isinstance(v, tuple) and v and all(isinstance(x, str) for x in v):
            return list(v)
    return None


def parse(key, text):
    """Plain text from a person -> the value the schema expects (still unchecked)."""
    if not isinstance(text, str):
        return text
    kind = kind_of(key)
    text = text.strip()
    if kind == "bool":
        return config._coerce("bool", text)
    return config._coerce(kind, text)


def check_one(key, value):
    """(clean value, problem or None) using the schema's own check."""
    section, _, name = key.partition(".")
    value, err = config.SCHEMA[section][name][1](value)
    return value, err


def default_for(key, suggestions=None, answers=None):
    """What a question defaults to. A default written in terms of another answer ({name}-queue, /opt/{name}) follows THAT answer when it is known: a reinstall under
    another name must default its repositories and folders to that name, not to the built-in one."""
    section, _, name = key.partition(".")
    if suggestions and key in suggestions:
        return suggestions[key]
    default = config.SCHEMA[section][name][0]
    if not isinstance(default, str):
        return default
    answers = answers or {}
    ident = str(answers.get("identity.name") or "armada")
    worker = str(answers.get("server.worker_user") or "armworker")
    return default.replace("{name}", ident).replace("{worker_user}", worker)


def show(value):
    return ", ".join(map(str, value)) if isinstance(value, list) else ("yes" if value is True else "no" if value is False else "" if value is None else str(value))


def count_to_ask(halves, given=None, only=None, advanced=False):
    """How many questions a person would be asked across these halves (each question once): not already answered, and applicable with default answers."""
    given, seen = dict(given or {}), set()
    for q in QUESTIONS:
        key = q["key"]
        if q["half"] not in tuple(halves) + ("both",) or key in given or (only and key not in only) or key in seen or (q["advanced"] and not advanced):
            continue
        if q.get("when") and not q["when"]({**{k: default_for(k) for k in BY_KEY}, **given}):
            continue
        seen.add(key)
    return len(seen)


BACK = "back"        # returned in place of the answers when the person stepped back past the first question of a flow (only when allow_back is set)


ARMADA_ONLY_MODULES = ["job-isolation", "auditd-canaries", "state-permissions"]       # the protections that change nothing for other users of the machine (hardening.Module.affects)


def derive(flat):
    """What a purpose decides, unless the person said otherwise: a shared or special-use computer defaults to the protections that affect only armada's own jobs, and special use shows tool folders to jobs."""
    purpose = flat.get("isolation.purpose")
    if purpose and purpose != "armada-only":
        flat.setdefault("hardening.modules", list(ARMADA_ONLY_MODULES))
        flat.setdefault("hardening.offered", [m for m in config.SCHEMA["hardening"]["modules"][0] if m not in ARMADA_ONLY_MODULES])        # the ones that change the whole machine: offered one by one, skipped by default
    if purpose == "special-use":
        flat.setdefault("isolation.mode", "relaxed")
    return flat


def _nest(flat):
    derive(flat)
    nested = {}
    for key, value in flat.items():
        section, _, name = key.partition(".")
        nested.setdefault(section, {})[name] = value
    return nested


def _extras(given, only, flat):
    """Settings that have no question (hardening.modules, registry.packs, ...) can still be given."""
    for key, raw in given.items():
        if key not in BY_KEY and _known(key) and not (only and key not in only):
            value, err = check_one(key, parse(key, raw))
            if err:
                raise WizardError([f"{key} {err} (got {raw!r})"])
            flat[key] = value


def collect(half, *, ask=None, say=None, given=None, suggestions=None, use_defaults=False, only=None, ui=None, blanks=None, allow_back=False, pre_items=None, confirm=None, advanced=False):
    """Run the questions that belong to `half` (a name, or several: 'client', 'server'). Returns the answers as a nested dict and the list of unanswered
    required settings. `given` ({'section.key': value}) is used instead of asking; with use_defaults nothing is asked at all.
    With `ui` (the terminal screens) the questions are a flow the person can step back through; if `allow_back` is set and they step back before the first
    question, (BACK, None) is returned so the caller can take them to an earlier step. `pre_items` are answered lines from an earlier step, shown above.
    `confirm` is the text of a last screen (every answer, then Enter to go on or the up arrow to change one) shown before the flow ends.
    Advanced questions are only asked with `advanced` (or, on the terminal screens, when the person presses A on the last screen); otherwise their default applies."""
    say = say or _sink()
    halves = (half,) if isinstance(half, str) else tuple(half)
    if ui is not None and not use_defaults:
        return _flow(halves, dict(given or {}), suggestions or {}, only, ui, blanks, allow_back, list(pre_items or []), confirm, advanced)
    given, suggestions, flat = dict(given or {}), suggestions or {}, {}
    missing = []
    for q in QUESTIONS:
        key = q["key"]
        if q["half"] not in halves + ("both",) or (only and key not in only):
            continue
        if q.get("when") and not q["when"]({**{k: default_for(k) for k in BY_KEY}, **flat}):
            continue
        default = default_for(key, suggestions, {**given, **flat})
        asked = key not in given and ask is not None and not use_defaults and (advanced or not q["advanced"])
        if key in given:
            raw = given[key]
        elif not asked:
            raw = default
        else:
            raw = _ask_one(q, default, ask, say)
        if raw in (None, "") and q.get("required"):
            missing.append(key)
            continue
        if raw in (None, "") and default in (None, ""):
            if asked and blanks is not None:
                blanks.add(key)                          # answered by leaving it empty: do not ask it again in another half
            continue
        value, err = check_one(key, parse(key, raw))
        if err:
            if not asked:
                raise WizardError([f"{key} {err} (got {raw!r})"])
            raw = _ask_one(q, default, ask, say, problem=err)
            value, err = check_one(key, parse(key, raw))
            if err:
                raise WizardError([f"{key} {err} (got {raw!r})"])
        flat[key] = value
    _extras(given, only, flat)
    return _nest(flat), missing


def _ask_one(q, default, ask, say, problem=None):
    """Ask until the answer passes the schema's check. An empty answer takes the default. (The plain-text way.)"""
    key = q["key"]
    opts = options_of(key)
    for _ in range(5):
        shown = show(default)
        say(f"\n{q['title']}")
        say(f"  {q['why']}")
        if q.get("choices"):
            for n, (value, desc) in enumerate(q["choices"], 1):
                say(f"    {n}  {value:<18} {desc}")
        elif opts:
            say("  Choices: " + ", ".join(opts))
        if problem:
            say(f"  That did not work: {problem}")
        answer = ask(f"  [{shown}] " if shown else "  ").strip()
        raw = answer if answer != "" else default
        if raw in (None, ""):
            if q.get("required"):
                problem = "this one needs an answer"
                continue
            return raw
        _value, problem = check_one(key, parse(key, _numbered(q, raw)))
        if not problem:
            return _numbered(q, raw)
    return raw


def _numbered(q, text):
    """A choice can be given by its number in the list."""
    if q.get("choices") and isinstance(text, str) and text.strip().isdigit() and 1 <= int(text) <= len(q["choices"]):
        return q["choices"][int(text) - 1][0]
    return text


def _flow(halves, given, suggestions, only, ui, blanks, allow_back, pre_items, confirm=None, advanced=False):
    """The questions as a flow on the terminal screens: forward with Enter, back with the up arrow (your earlier answer ready to change)."""
    every = [q for q in QUESTIONS if q["half"] in halves + ("both",) and not (only and q["key"] not in only)]
    shown_advanced = [advanced]                    # turned on from the last screen
    qs = [q for q in every if advanced or not q["advanced"]]
    defaults = {k: default_for(k) for k in BY_KEY}
    parsed, missing = {}, []
    for q in every:                                # answers that were handed in rather than asked (advanced ones too: they are not asked, but they count)
        key = q["key"]
        if key not in given:
            continue
        raw, default = given[key], default_for(key, suggestions, given)
        if raw in (None, "") and q.get("required"):
            missing.append(key)
        elif not (raw in (None, "") and default in (None, "")):
            value, err = check_one(key, parse(key, raw))
            if err:
                raise WizardError([f"{key} {err} (got {raw!r})"])
            parsed[key] = value
    answers, blank_here = {}, set()
    context = {}                                   # every answer handed in, even for questions outside this flow, so a follow-up question knows its condition
    for key, raw in given.items():
        if key in BY_KEY and raw not in (None, ""):
            value, err = check_one(key, parse(key, raw))
            if not err:
                context[key] = value

    def applicable(q):
        if q["key"] in given or (q["advanced"] and not shown_advanced[0]):
            return False
        return not q.get("when") or bool(q["when"]({**defaults, **context, **parsed, **answers}))

    def visible():
        return [q for q in every if applicable(q)]

    def display(q):
        key = q["key"]
        return "set" if q.get("secret") else ("(none)" if key in blank_here else show(answers[key]))

    def neighbour(q, step):
        vis = visible()
        i = vis.index(q) + step if q in vis else (0 if step > 0 else len(vis) - 1)
        return vis[i] if 0 <= i < len(vis) else None

    vis = visible()
    cur, problem = (vis[0] if vis else None), None
    while True:
        while cur is not None:
            vis, key = visible(), cur["key"]
            idx = vis.index(cur)
            items = pre_items + [(x["label"], display(x)) for x in vis[:idx] if x["key"] in answers or x["key"] in blank_here]
            default = answers[key] if key in answers else default_for(key, suggestions, {**given, **answers})
            total = len(pre_items) + len(vis)
            if only and getattr(ui, "total_hint", 0):          # a short first pass of a longer walk: show the whole walk's size from the start
                total = max(total, ui.total_hint)
            view = {"items": items, "pos": len(pre_items) + idx, "total": total, "can_back": idx > 0 or allow_back, "prefill": ui.rawtext.get(key, "")}
            result = ui.ask(cur, default, [v for v, _ in cur["choices"]] if cur.get("choices") else options_of(key), problem, show(default), view)
            problem = None
            if result[0] == "back":
                if len(result) > 1:
                    ui.rawtext[key] = result[1]              # keep what was typed (even a hidden address) for when the person comes back
                earlier = neighbour(cur, -1)
                if earlier is None:
                    return BACK, None
                cur = earlier
                continue
            text = _numbered(cur, result[1].strip())
            ui.rawtext[key] = text
            raw = text if text != "" else default
            if raw in (None, ""):
                if cur.get("required"):
                    problem = "this one needs an answer"
                    continue
                answers.pop(key, None)
                blank_here.add(key)
                if blanks is not None:
                    blanks.add(key)
            else:
                value, err = check_one(key, parse(key, raw))
                if err:
                    problem = err
                    continue
                answers[key] = value
                blank_here.discard(key)
            cur = neighbour(cur, +1)
        vis = visible()
        if confirm and vis:
            shown = pre_items + [(x["label"], display(x)) for x in vis if x["key"] in answers or x["key"] in blank_here]
            hidden = 0 if shown_advanced[0] else len([q for q in every if q["advanced"] and q["key"] not in given and (not q.get("when") or bool(q["when"]({**defaults, **context, **parsed, **answers})))])
            verdict = ui.confirm(shown, len(pre_items) + len(vis), confirm, hidden)
            if verdict == "back":
                cur = vis[-1]
                continue
            if verdict == "advanced":
                shown_advanced[0] = True
                later = [q for q in visible() if q["advanced"]]
                cur = later[0] if later else None
                continue
        break
    keep = {q["key"] for q in visible()}
    flat = {**parsed, **{k: v for k, v in answers.items() if k in keep}}
    _extras(given, only, flat)
    vis = visible()
    ui.review = (pre_items + [(x["label"], display(x)) for x in vis if x["key"] in answers or x["key"] in blank_here], len(pre_items) + len(vis))
    return _nest(flat), missing


def validate_answers(nested):
    """Whole-config validation (cross-field rules too). Returns (clean, problems)."""
    return config.validate(nested)


def parse_set(pairs):
    """['server.host=worker.example', ...] -> {'server.host': 'worker.example'}; unknown keys are an error."""
    out, problems = {}, []
    for p in pairs or []:
        key, eq, val = p.partition("=")
        if not eq or key not in BY_KEY and not _known(key):
            problems.append(f"--set {p!r}: use section.key=value with a known setting")
            continue
        out[key] = val
    if problems:
        raise WizardError(problems)
    return out


def _known(key):
    section, _, name = key.partition(".")
    return name in config.SCHEMA.get(section, {})
