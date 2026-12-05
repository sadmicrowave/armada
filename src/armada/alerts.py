"""Telling a human, and locking the worker when something is wrong.

Two separate events, on purpose:
  * a QUARANTINE / BREACH alert says what was withheld and why (one plain sentence, never the matched text), and
  * a LOCKDOWN alert says the whole machine is now locked, once, when the lockdown starts.
While locked, reminders go out on a schedule (default 1, 6, 24 hours, then daily, at normal priority) because a quiet phone must not
mean "all is well". Alerts stay short: they carry no class names, rule names, file paths or addresses; those are in the log.
"""
import json
import os
import subprocess
import urllib.request
from pathlib import Path

from .guard import why_text
from .util import human_hours, iso, now, parse_iso

DEFAULT_NEXT_STEPS = "Review: arm-admin quarantine\nThen clear: arm-admin unlock"


class Notifier:
    """Sends an alert to the log, to syslog and, if configured, to an https push endpoint (ntfy style). A failing channel never raises."""

    def __init__(self, url="", token="", opener=None, log=None, syslog=True, product="armada"):
        self.url, self.token, self.product = url or "", token or "", product
        self._open = opener or (lambda req: urllib.request.urlopen(req, timeout=8).close())
        self._log = log or (lambda msg: None)
        self._syslog = syslog

    def send(self, title, body, fields=None, tags="rotating_light", priority="urgent"):
        """`fields` is [(label, value)]: the phone gets one labelled line each. The log keeps one short line."""
        push = "\n".join(f"{k}: {v}" for k, v in fields if v) if fields else body
        self._log(f"SECURITY ALERT: {title}: {body}")
        if self._syslog:
            try:
                subprocess.run(["logger", "-p", "auth.alert", "-t", self.product, f"{title}: {body}"], timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        if not self.url.startswith("https://"):
            return False
        headers = {"Title": title.encode("ascii", "replace").decode(), "Priority": priority, "Tags": tags}
        if self.token:                       # a protected or self-hosted topic: the topic name is then not the only secret
            headers["Authorization"] = "Bearer " + self.token
        try:
            self._open(urllib.request.Request(self.url, data=push.encode("utf-8"), method="POST", headers=headers))
            return True
        except Exception as e:               # an alert channel being down must never break a pass
            self._log(f"alert push failed: {e}")
            return False


def reminders_due(elapsed_h, remind_at, repeat_h):
    """How many reminders should have been sent by now."""
    n = sum(1 for h in remind_at if elapsed_h >= h)
    if remind_at and elapsed_h >= remind_at[-1] and repeat_h > 0:
        n += int((elapsed_h - remind_at[-1]) // repeat_h)
    return n


class LockHeld(Exception):
    """The root-owned lockdown record is still there, so nothing was unlocked. The message says why."""


class Lockdown:
    """The lock file, its reminders, and the two alerts. While `locked()` is true no job may start.

    The worker's own file can be deleted by anything running as the worker. So the root helper keeps a second record (`root_file`) the worker can read and
    cannot remove; `ask(request) -> {status, note}` talks to the helper. A worker with no helper (Windows) passes neither."""

    def __init__(self, state, notifier, seclog, product="armada", next_steps=DEFAULT_NEXT_STEPS,
                 remind_at=(1, 6, 24), repeat_h=24, clock=now, root_file=None, ask=None):
        self.root_file, self.ask = Path(root_file) if root_file else None, ask
        self.state, self.notifier, self.seclog = Path(state), notifier, seclog
        self.product, self.next_steps = product, next_steps
        self.remind_at, self.repeat_h, self.clock = list(remind_at), repeat_h, clock

    @property
    def file(self):
        return self.state / "lockdown"

    @staticmethod
    def _read(path):
        try:
            doc = json.loads(path.read_text())
            return doc if isinstance(doc, dict) else {"reason": "unreadable lockdown file"}
        except FileNotFoundError:
            return None                                          # the only case that means "not locked"
        except OSError as e:                                     # the file is there but cannot be read: fail closed, with the real reason
            return {"reason": f"the lockdown file cannot be read ({e.strerror or type(e).__name__})"}
        except (ValueError, RecursionError):                     # RecursionError: very deeply nested JSON
            return {"reason": "unreadable lockdown file"}

    def held(self):
        """The root-owned record, or None."""
        if self.root_file is None:
            return None
        # a folder this account may not enter was made by root before it held any record (the helper opens it when it writes one); the worker cannot change it
        folder = self.root_file.parent
        if folder.is_dir() and not os.access(folder, os.X_OK):
            return None
        return self._read(self.root_file)

    def locked(self):
        own = self._read(self.file)                              # read first: an unlock removes the root record first, so a missing own file is not mistaken
        root = self.held()
        if root is None:
            return own
        return {**root, "tampered": True} if own is None else root

    def _secure(self, record):
        """Ask the helper to hold the record. None when it does, else why not."""
        if self.ask is None:
            return None
        answer = self.ask({"op": "lock", "record": record})
        return None if answer.get("status") == "ok" else answer.get("note") or "the root helper did not answer"

    def _write(self, record, why):
        self.file.write_text(json.dumps({**record, **({"unsecured": why} if why else {})}))

    def public_status(self):
        """What may be published (security.json): that it is locked and since when, never details."""
        st = self.locked()
        doc = {"locked": bool(st), "updated": iso(self.clock())}
        if st:
            doc.update({k: st.get(k) for k in ("since", "job", "class", "rules", "kind")})
        return doc

    def engage(self, kind, job, rules, cls=None, detail=None):
        """Record the event, lock, and alert. `kind` is 'quarantine' (a result was withheld) or 'breach' (a decoy credential was exposed
        or read). The lockdown alert is sent only when this event starts the lockdown. Returns the event."""
        previous = self.locked()
        event = {"kind": kind, "job": job, "class": cls, "rules": sorted(rules)}
        self.seclog.append({**event, **({"detail": detail} if detail else {})})
        since = (previous or {}).get("since") or iso(self.clock())     # a second event does not restart the reminder clock
        record = {**event, "since": since, **({"detail": detail} if detail else {})}
        self._write(record, None)                                # locked from this moment, whether or not the helper answers
        why = self._secure(record)
        if why:
            self._write(record, why)
            self.notifier._log(f"the lockdown is not held by the root helper yet ({why}); trying again each pass")
        what = ("a job's output was withheld by the security guard" if kind == "quarantine" and cls is not None
                else "a decoy credential was exposed in a job's output" if kind == "breach" and cls is not None
                else "something read a decoy credential file")
        fields = [("What", what), ("Why", why_text(rules))] + ([("Job", job)] if cls is not None else [])
        self.notifier.send(f"{self.product} {kind.upper()}", f"{what}. Review it: arm-admin quarantine.", fields=fields,
                           tags="warning" if kind == "quarantine" else "rotating_light")
        if previous:
            self.notifier._log("lockdown already active; not announcing it again")
        else:
            self.notifier.send(f"{self.product} LOCKDOWN", f"locked down after {kind} (job {job}). No new jobs will start.",
                               fields=[("State", "LOCKED DOWN: no new jobs will start; running jobs finish"),
                                       ("Next", self.next_steps.replace("\n", "; "))], tags="lock")
        return event

    def clear(self, order=None):
        """Unlock. Returns the state that was cleared, or None if it was not locked. While the root record exists this needs the signed order text, which
        the helper checks for itself; without it, or when the helper refuses, raises LockHeld and changes nothing."""
        st = self.locked()
        if not st:
            return None
        if self.held() is not None:
            if order is None or self.ask is None:
                raise LockHeld("it takes a signed order (arm-admin unlock) or root on the worker (sudo arm-update --unlock)")
            answer = self.ask({"op": "unlock", "order": order})
            if answer.get("status") != "ok":
                raise LockHeld(answer.get("note") or "the root helper did not answer")
        self.file.unlink(missing_ok=True)
        (self.state / "lockdown-tamper").unlink(missing_ok=True)
        (self.state / "lockdown-reminders").unlink(missing_ok=True)
        self.seclog.append({"kind": "unlock", "was": st.get("job")})
        return st

    def remind_if_due(self):
        """Call every pass while locked. First: ask the helper again if it did not answer when the lock started, and log (once) a deleted lock file. Sends at most one reminder per call and never repeats one already sent. Returns True if it sent one."""
        own = self._read(self.file)
        if own and own.get("unsecured") and self.held() is None:     # only a lock the helper never took: a half-finished unlock is not locked again
            record = {k: v for k, v in own.items() if k != "unsecured"}
            if not self._secure(record):
                self._write(record, None)
        st = self.locked()
        if st and st.get("tampered"):
            seen = self.state / "lockdown-tamper"
            if not seen.exists() or seen.read_text() != str(st.get("since")):
                self.seclog.append({"kind": "tamper", "detail": "the worker's lockdown file was removed without an unlock; still locked"})
                seen.write_text(str(st.get("since")))
        since = parse_iso((st or {}).get("since"))
        if not st or since is None:
            return False
        elapsed_h = (self.clock() - since).total_seconds() / 3600
        mark = self.state / "lockdown-reminders"
        try:
            sent = json.loads(mark.read_text()) if mark.exists() else {}
        except ValueError:
            sent = {}
        done = sent.get("sent", 0) if sent.get("since") == st["since"] else 0
        due = reminders_due(elapsed_h, self.remind_at, self.repeat_h)
        if due <= done:
            return False
        mark.write_text(json.dumps({"since": st["since"], "sent": due}))      # recorded first: a failed push must not repeat every pass
        age = human_hours(elapsed_h)
        self.notifier.send(f"{self.product} STILL LOCKED", f"still locked down after {age}",
                           fields=[("State", f"still LOCKED DOWN after {age}: no jobs are running"), ("Why", why_text(st.get("rules") or [])),
                                   ("Next", self.next_steps.replace("\n", "; "))], tags="hourglass", priority="default")
        return True
