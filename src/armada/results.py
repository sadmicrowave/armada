"""What leaves the worker for a result: only what the class declares, capped, and for a failure only the error messages.

  shape_output     publish only the declared JSON fields, then cap the length.
  failure_summary  the top-level error lines of a failed command, never its stack traces (frames and source excerpts can hold paths,
                   addresses and other things that should not leave the machine).
  OutputKeeper     the full output of a failed command stays on the worker (mode 0600) for a while, so a human can find out why; the output of a
                   succeeded command stays for a shorter time, cut and capped, once the guard has cleared it.
"""
import json
import re
import time
from pathlib import Path
from .words import plural

OUTPUT_KEEP_DAYS = 30
OUTPUT_KEEP_CHARS = 2_000_000
_ERROR_LINE = re.compile(r"^[A-Za-z_][\w.]*(Error|Exception)\b:[^\n]*")                      # a traceback's last line starts in column 0
_SUMMARY_LINE = re.compile(r"^(Ran \d+ tests?\b.*|FAILED\b.*|OK\b.*|\d+ (failed|passed|errors?)\b.*|npm ERR!.*|make: \*\*\*.*|(error|fatal)\b.*"
                           r"|.*\b(cannot|no such file|not found|permission denied|undefined reference|unable to)\b.*)$", re.I)


def shape_output(cls, text, default_cap):
    """Reduce a job's output to what the class says may be published: declared JSON keys only, then a length cap. Returns (text, note)."""
    keys, note = cls.get("output_keys"), ""
    if keys:
        try:
            obj = json.loads(text)
            if not isinstance(obj, dict):
                raise ValueError
            dropped = [k for k in obj if k not in keys]
            text = json.dumps({k: obj[k] for k in keys if k in obj}, indent=2)
            if dropped:
                note = f"{plural(len(dropped), 'undeclared output field')} not published"
        except ValueError:
            return "", "output was not the declared JSON shape, so none of it was published"
    cap = int(cls.get("output_max_chars", default_cap))
    return text[:cap] + ("\n[truncated]" if len(text) > cap else ""), note


def kept_output_note(product, jid):
    """The one line that comes with a shortened result: what was cut and the one command that reads the rest."""
    return f"only the error lines were sent; the full output is on {product}: read it there with `arm-admin output {jid}`"


def failure_summary(text, max_lines=8, max_len=300, where="on the worker"):
    """The top-level error messages from a failed command's output: the exception lines (the last line of each traceback), test-runner and
    build summary lines, or the last few lines when nothing like that is found."""
    keep, seen = [], set()
    for line in (text or "").replace("\r", "").split("\n"):
        line = line.strip("\x00").rstrip()
        if _ERROR_LINE.match(line) or (line and not line[0].isspace() and _SUMMARY_LINE.match(line)):
            line = line[:max_len]
            if line not in seen:
                seen.add(line)
                keep.append(line)
    if not keep:
        keep = [l[:max_len] for l in (text or "").splitlines() if l.strip() and not l.startswith((" ", "\t"))][-5:]
    more = len(keep) - max_lines
    keep = keep[:max_lines]
    return "\n".join(keep) + (f"\n[{plural(more, 'more error line')} {where}]" if more > 0 else "")


OK_KEEP_DAYS = 7
OK_KEEP_JOB_KB = 256
OK_KEEP_TOTAL_MB = 100


class OutputKeeper:
    """Kept output sits in one folder (0700), one file per job (0600). A failed command's file is `JOB.txt` (kept keep_days); a succeeded command's is
    `JOB.ok.txt` (kept ok_days, cut to ok_job_kb, and the oldest go first while the total is above ok_total_mb). ok_days = 0 keeps none."""

    def __init__(self, state, keep_days=OUTPUT_KEEP_DAYS, keep_chars=OUTPUT_KEEP_CHARS, ok_days=OK_KEEP_DAYS, ok_job_kb=OK_KEEP_JOB_KB, ok_total_mb=OK_KEEP_TOTAL_MB):
        self.dir, self.keep_days, self.keep_chars = Path(state) / "output", keep_days, keep_chars
        self.ok_days, self.ok_job_kb, self.ok_total_mb = ok_days, ok_job_kb, ok_total_mb

    def keep(self, jid, text):
        self.dir.mkdir(mode=0o700, exist_ok=True)
        f = self.dir / f"{jid}.txt"
        f.write_text((text or "")[:self.keep_chars])
        f.chmod(0o600)

    def keep_ok(self, jid, text):
        """Keep a succeeded command's output (the caller has already had the guard clear it). Returns None when nothing is kept (switched off, or no
        output), else the number of characters cut off the end (0 = all kept)."""
        if self.ok_days <= 0 or not text:
            return None
        self.dir.mkdir(mode=0o700, exist_ok=True)
        cap, cut = self.ok_job_kb * 1024, 0
        data = text.encode("utf-8")
        if len(data) > cap:
            kept = data[:cap].decode("utf-8", "ignore")
            cut, text = len(text) - len(kept), kept
        f = self.dir / f"{jid}.ok.txt"
        f.write_text(text)
        f.chmod(0o600)
        if cut:
            (self.dir / f"{jid}.ok.cut").write_text(str(cut))
            (self.dir / f"{jid}.ok.cut").chmod(0o600)
        self.prune_ok_total()
        return cut

    def _ok_files(self):
        return sorted(self.dir.glob("*.ok.txt"), key=lambda f: f.stat().st_mtime) if self.dir.exists() else []

    def _drop_ok(self, f):
        f.unlink(missing_ok=True)
        f.with_name(f.name[:-len(".txt")] + ".cut").unlink(missing_ok=True)

    def prune_ok_total(self):
        """Drop the oldest kept successful output until the total fits ok_total_mb. Returns how many went."""
        files, n = self._ok_files(), 0
        total = sum(f.stat().st_size for f in files)
        for f in files:
            if total <= self.ok_total_mb * 1024 * 1024:
                break
            total -= f.stat().st_size
            self._drop_ok(f)
            n += 1
        return n

    @staticmethod
    def _valid(jid):
        return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]{3,63}", jid or ""))

    def read(self, jid):
        """The kept output of a failed or a succeeded command, or None if there is none (the id is a plain job id, so it cannot name another file)."""
        f = self.dir / f"{jid}.txt"
        if self._valid(jid) and f.exists():
            return f.read_text()
        ok = self.read_ok(jid)
        return ok[0] if ok else None

    def read_ok(self, jid):
        """(text, characters cut off) of a succeeded command's kept output, or None."""
        f = self.dir / f"{jid}.ok.txt"
        if not self._valid(jid) or not f.exists():
            return None
        cut = f.with_name(f"{jid}.ok.cut")
        try:
            n = int(cut.read_text()) if cut.exists() else 0
        except ValueError:
            n = 0
        return f.read_text(), n

    def listing(self, limit=30):
        """[(job id, size_kb, age_seconds, "failed" or "succeeded")] newest first."""
        files = [f for f in self.dir.glob("*.txt")] if self.dir.exists() else []
        files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
        return [(f.name[:-len(".ok.txt")] if f.name.endswith(".ok.txt") else f.stem, f.stat().st_size // 1024, time.time() - f.stat().st_mtime,
                 "succeeded" if f.name.endswith(".ok.txt") else "failed") for f in files[:limit]]

    def prune(self, now=None):
        """Delete kept output older than its keep time (failed: keep_days, succeeded: ok_days). Returns how many files went."""
        n, now = 0, now or time.time()
        for f in self.dir.glob("*.txt") if self.dir.exists() else []:
            days = self.ok_days if f.name.endswith(".ok.txt") else self.keep_days
            if f.stat().st_mtime < now - days * 86400 or (f.name.endswith(".ok.txt") and self.ok_days <= 0):
                self._drop_ok(f) if f.name.endswith(".ok.txt") else f.unlink(missing_ok=True)
                n += 1
        for f in self.dir.glob("*.ok.cut") if self.dir.exists() else []:
            if not f.with_name(f.name[:-len(".cut")] + ".txt").exists():
                f.unlink(missing_ok=True)
        return n
