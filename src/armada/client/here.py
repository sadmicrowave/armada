"""The folder's own settings: `.armada.toml`, the file `arm-run use` writes in a working folder (the way an assistant's instructions file holds what it should know about a folder).

It says which worker this folder's jobs go to, and may name single commands (job classes) that go to a different worker. It is plain TOML you can open and edit by hand; `arm-run use` is the
one command that reads and writes it, so a person, a script or an assistant can set it again later in one line. The nearest file at or above the folder you are in wins (as with `.git`), so a
project's file covers its sub-folders. An explicit `--worker` on the command line always wins over the file.

`~/.armada.toml` is the same file for the whole computer (like a global instructions file for folders): `arm-admin workers use WORKER --command CLASS` writes it. Where a job goes, most specific first:
this folder's [commands], then the computer's [commands] (a command dedicated to one worker everywhere), then this folder's `worker`, then the computer's `worker`. A command dedicated to a worker goes only there; the worker stays free for everything else (it is the command that is dedicated, never the machine).
"""
import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import refuse
from .repo import ClientError

FILE = ".armada.toml"
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HEADER = ("# armada: which worker jobs go to. Written by `arm-run use` (a folder) or `arm-admin workers use` (this computer, ~/.armada.toml); edit it freely.\n"
          "# worker = the worker every job from here goes to. [commands] = single job classes that go to a particular worker.\n"
          "# A command listed under [commands] goes only to that worker; the worker still takes other work.\n")


@dataclass
class Pins:
    path: Path
    worker: str = None
    commands: dict = field(default_factory=dict)             # job class -> worker

    def command_for(self, cls):
        if cls in self.commands:
            return self.commands[cls], f"{cls} is set to this worker in {self.path}"
        return None, None

    def worker_for(self):
        return (self.worker, f"{self.path} sends everything from here to this worker") if self.worker else (None, None)

    def for_class(self, cls):
        """(worker, what pinned it) for a job of this class from this one file, or (None, None)."""
        return self.command_for(cls) if cls in self.commands else self.worker_for()

    def empty(self):
        return not self.worker and not self.commands


def global_path():
    """The computer's own file, ~/.armada.toml."""
    return Path(os.path.expanduser("~")) / FILE


def _unreadable(e, folder=None):
    return refuse.error("folder.unreadable", *([("Folder", str(folder))] if folder else []), reason=str(e))


def cwd():
    """The folder you are in, or the folder.unreadable refusal (no permission, or it was deleted). The one way the client asks for it."""
    folder = None
    try:
        folder = Path.cwd()
        os.stat(os.path.join(folder, "."))                    # Linux still names a folder that may not be entered
    except OSError as e:
        raise _unreadable(e, folder)
    return folder


def find(start=None):
    """The nearest folder .armada.toml at or above `start` (the folder you are in), or None. The computer's file in the home folder is the computer layer, never a folder's."""
    here = Path(start or cwd()).resolve()
    own = global_path().resolve()
    for d in (here, *here.parents):
        p = d / FILE
        try:
            mode = os.stat(p).st_mode                         # not is_file(): from Python 3.14 it calls a file we may not look at "not there"
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            raise _unreadable(e, here)
        if stat.S_ISREG(mode) and p != own:
            return p
    return None


def global_pins():
    """The computer's Pins (an empty one when the file does not exist)."""
    p = global_path()
    return read(p) if p.is_file() else Pins(p)


def read(path):
    """The pins in a file. A file that cannot be read says so with the tool's own words and how to fix it."""
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise refuse.error("pin.file.unreadable", ("File", str(path)), reason=str(e))
    cmds = raw.get("commands") or {}
    worker = raw.get("worker")
    bad = [k for k, v in {"worker": worker, **cmds}.items() if v is not None and not (isinstance(v, str) and NAME.match(v))]
    if bad or not isinstance(cmds, dict):
        raise refuse.error("pin.file.bad_value", ("File", str(path)), bad=", ".join(bad) or "commands")
    return Pins(Path(path), worker, dict(cmds))                    # an old `reserved = [...]` line (a first idea, dropped) is ignored and disappears the next time the file is written


def pins_for(start=None):
    """The Pins that apply to the folder `start`, or None when no file is found."""
    p = find(start)
    return read(p) if p else None


def pin_for(cls, start=None):
    """(worker, why) a job of class `cls` run from `start` is pinned to, or (None, None). Most specific first: the folder's command, the computer's command, the folder's worker, the computer's worker."""
    folder, mine = pins_for(start), global_pins()
    for pins, ask in ((folder, "command_for"), (mine, "command_for")):
        w, why = getattr(pins, ask)(cls) if pins else (None, None)
        if w:
            return w, why + (" (for every folder on this computer)" if pins is mine else "")
    for pins in (folder, mine):
        w, why = pins.worker_for() if pins else (None, None)
        if w:
            return w, why
    return None, None


def command_pin(cls, start=None):
    """The worker a COMMAND (not the folder as a whole) is dedicated to, from the folder's file or else the computer's, or (None, None): what `arm-run classes` shows."""
    for pins in (pins_for(start), global_pins()):
        w, why = pins.command_for(cls) if pins else (None, None)
        if w:
            return w, why
    return None, None


def _q(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def save(pins):
    """Write the file (header, the worker, then the commands). Nothing left to say removes the file."""
    if pins.empty():
        Path(pins.path).unlink(missing_ok=True)
        return
    lines = [HEADER]
    if pins.worker:
        lines.append(f"worker = {_q(pins.worker)}\n")
    if pins.commands:
        lines.append("\n[commands]\n")
        lines += [f"{k} = {_q(v)}\n" if NAME.match(k) else f"{_q(k)} = {_q(v)}\n" for k, v in sorted(pins.commands.items())]
    Path(pins.path).write_text("".join(lines), encoding="utf-8")


def check_name(kind, value):
    if not NAME.match(value or ""):
        raise refuse.error("name.invalid", (kind.capitalize(), repr(value)), steps=[])
