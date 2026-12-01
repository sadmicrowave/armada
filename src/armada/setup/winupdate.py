"""Bring an installed Windows worker to a release already chosen and verified (scope: docs/design/WINDOWS-UPDATE.md).

The release is chosen on THIS computer by winrelease.select_verified (a signed tag); this module only swaps it in: stop the worker task, keep a copy of the working release, fetch the new commit into place
(winrelease.fetch refuses any commit but the one asked for), start the task, run a self-test, and put the kept copy back when the fetch or the self-test fails. Same transport as wintools: the script on
standard input, one `CT-RESULT {json}` or `CT-ERROR {json}` line. Nothing here runs a Windows command on this computer. The PowerShell and the real swap are NOT verified without a Windows computer."""
import time

from .. import refusals
from . import winrelease, wintask
from .winlayout import ROOT
from .wintools import POWERSHELL, WinToolsError, parse_result

_PRE = """$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Fail($what, $detail) {{ Write-Output ('CT-ERROR ' + (@{{what = $what; detail = [string]$detail}} | ConvertTo-Json -Compress)); exit 1 }}
$root = [Environment]::ExpandEnvironmentVariables('{root}')
$rel = Join-Path $root 'release'
$prev = Join-Path $root 'release.previous'
"""


def _script(root, body):
    if not isinstance(root, str) or ".." in root or not winrelease.TOOLS_RE.match(root):
        raise refusals.refuse("win.arg.folder", value=root)
    return _PRE.format(root=root) + "try {\n" + body + "\n} catch { Fail 'script' $_.Exception.Message }\n\n"


def snapshot_script(root=ROOT):
    """Copy the working release to release.previous (data only, like the fetch) and report the commit it holds."""
    return _script(root, r"""  if (-not (Test-Path (Join-Path $rel '.git'))) { Fail 'release' 'there is no installed release to update: run arm-setup add-worker first' }
  $git = (Get-Command git -ErrorAction SilentlyContinue).Source
  if (-not $git) { $git = Join-Path $root 'tools\git\cmd\git.exe' }
  $ErrorActionPreference = 'Continue'
  $have = ((& $git -C $rel rev-parse HEAD 2>$null) -join '').Trim()
  & robocopy.exe $rel $prev /MIR /COPY:D /DCOPY:D /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { Fail 'release' "keeping a copy of the working release failed (robocopy exit $LASTEXITCODE)" }
  Write-Output ('CT-RESULT ' + (@{commit = $have; kept = $prev} | ConvertTo-Json -Compress))""")


def restore_script(root=ROOT):
    """Copy release.previous back INTO the release folder (its access rules stay), as the fetch does."""
    return _script(root, r"""  if (-not (Test-Path $prev)) { Fail 'release' 'there is no kept copy of the previous release to put back' }
  $ErrorActionPreference = 'Continue'
  & robocopy.exe $prev $rel /MIR /COPY:D /DCOPY:D /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { Fail 'release' "putting the previous release back failed (robocopy exit $LASTEXITCODE)" }
  Write-Output ('CT-RESULT ' + (@{restored = $true} | ConvertTo-Json -Compress))""")


def _run(runner, script):
    return parse_result(runner(list(POWERSHELL), script)[1])


def installed_script(root=ROOT):
    """Read-only: the commit the release folder holds ('' when there is none)."""
    return _script(root, r"""  $git = (Get-Command git -ErrorAction SilentlyContinue).Source
  if (-not $git) { $git = Join-Path $root 'tools\git\cmd\git.exe' }
  $ErrorActionPreference = 'Continue'
  $have = ''
  if (Test-Path (Join-Path $rel '.git')) { $have = ((& $git -C $rel rev-parse HEAD 2>$null) -join '').Trim() }
  Write-Output ('CT-RESULT ' + (@{commit = $have} | ConvertTo-Json -Compress))""")


def installed(runner, root=ROOT):
    return _run(runner, installed_script(root)).get("commit", "")


def update(runner, url, commit, selftest, root=ROOT):
    """Swap the worker to `commit` (already chosen and verified by the caller). `selftest()` returns (ok, detail) once the task has been started again.
    Returns {commit, changed, rolled_back, detail}: changed False when it already was that commit (nothing is stopped); rolled_back True when the previous release was put back, with the real error in `detail`.
    Raises WinToolsError only when the swap failed AND the previous release could not be put back (the message says so and where the copy is)."""
    if installed(runner, root) == commit:
        return {"commit": commit, "changed": False, "rolled_back": False, "detail": "already current"}
    wintask.stop(runner, root=root)
    kept = _run(runner, snapshot_script(root))
    failure = None
    try:
        winrelease.fetch(runner, url, commit, dest=root + "\\release", tools_dir=root + "\\tools")
        wintask.start(runner, root=root)
        ok, detail = selftest()
        if not ok:
            failure = detail or "the self-test did not pass"
    except WinToolsError as e:
        failure = f"{e.what}: {e.detail}"
    if failure is None:
        return {"commit": commit, "changed": True, "rolled_back": False, "detail": ""}
    try:
        wintask.stop(runner, root=root)
        _run(runner, restore_script(root))
        wintask.start(runner, root=root)
    except WinToolsError as e:
        raise WinToolsError("rollback", f"the update failed ({failure}) and the previous release could not be put back ({e.what}: {e.detail}); the working copy is kept in {root}\\release.previous")
    return {"commit": kept.get("commit", ""), "changed": False, "rolled_back": True, "detail": failure}


SELFTEST_JOB = "win-status"


def selftest(repos, wait_s=120, sleep=time.sleep, clock=time.monotonic):
    """Send the pack's test job through the real mailbox, the way arm-run does, and wait for its result. Returns (ok, detail); the detail has the status or the reason there was no result."""
    from ..client import submit as client_submit
    jid = client_submit.new_job_id(SELFTEST_JOB)
    client_submit.push_job(repos, jid, client_submit.build_job(SELFTEST_JOB, {}))
    t0, res = clock(), None
    while clock() - t0 < wait_s:
        sleep(5)
        repos.pull_results()
        res = repos.read_result(jid)
        if res and res.get("status") not in ("running", "queued", "approved", "waiting"):
            break
    if res and res.get("status") == "ok":
        return True, ""
    return False, f"{SELFTEST_JOB}: {(res or {}).get('status') or 'no result within ' + str(wait_s) + ' seconds'}"


def running_jobs(repos):
    """How many jobs the worker last published as running (None when it has published nothing)."""
    from ..admin import workers
    doc = workers.read_state(repos.results)
    if not doc:
        return None
    return int((doc.get("observed") or {}).get("running") or 0)


def wait_until_idle(repos, limit_s=600, sleep=time.sleep, clock=time.monotonic):
    """Wait for the running job to finish (the update stops the worker, which would end it). True when idle (or nothing is known to run), False when `limit_s` passed first."""
    t0 = clock()
    while True:
        if not running_jobs(repos):
            return True
        if clock() - t0 >= limit_s:
            return False
        sleep(10)
        repos.pull_results()
