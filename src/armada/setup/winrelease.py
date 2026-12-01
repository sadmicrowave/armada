"""Put the source of a Windows release on a Windows computer, over SSH, with PowerShell and the git the tools installer put there (scope: docs/design/WINDOWS-RELEASE-FETCH.md).

The release is the commit a `release-win-X.Y.Z` tag points to, found on THIS computer with `git ls-remote` (updatecheck.check_now(..., platform="windows")). The Windows computer fetches exactly that
commit from the release source into its own folder and the script compares the commit it ended up with to the one it was told: any difference is refused. Nothing in it is run here.
Same transport as wintools: the script on standard input, one `CT-RESULT {json}` or `CT-ERROR {json}` line. Standard library only.
"""
from .. import refusals, updatecheck
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from .wintools import DEFAULT_TOOLS, POWERSHELL, TOOLS_RE, WinToolsError, parse_result

DEFAULT_RELEASE = r"%ProgramData%\armada\release"
URL_RE = re.compile(r"^https://[A-Za-z0-9._~:/@%+=-]+$")                 # no quote, space or shell character can get into the script
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def fetch_script(url, commit, dest=DEFAULT_RELEASE, tools_dir=DEFAULT_TOOLS):
    if not URL_RE.match(url or ""):
        raise refusals.refuse("win.arg.url", value=url)
    if not SHA_RE.match(commit or ""):
        raise refusals.refuse("win.arg.commit", value=commit)
    for d in (dest, tools_dir):
        if not TOOLS_RE.match(d) or ".." in d:
            raise refusals.refuse("win.arg.folder", value=d)
    return f"""$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
function Fail($what, $detail) {{ Write-Output ('CT-ERROR ' + (@{{what = $what; detail = [string]$detail}} | ConvertTo-Json -Compress)); exit 1 }}
$dest = [Environment]::ExpandEnvironmentVariables('{dest}')
$tools = [Environment]::ExpandEnvironmentVariables('{tools_dir}')
try {{
  $git = $null
  $mingit = Join-Path $tools 'git\\cmd\\git.exe'
  $existing = Get-Command git -ErrorAction SilentlyContinue
  if ($existing) {{ $git = $existing.Source }} elseif (Test-Path $mingit) {{ $git = $mingit }}
  if (-not $git) {{ Fail 'git' 'there is no git on this computer: run the tools installer first (arm-setup add-worker)' }}
  $ErrorActionPreference = 'Continue'                                                     # git writes progress to stderr; PowerShell 5.1 would stop on it
  $changed = $false
  $have = ''
  if (Test-Path (Join-Path $dest '.git')) {{ $have = ((& $git -C $dest rev-parse HEAD 2>$null) -join '').Trim() }}
  if ($have -ne '{commit}') {{
    $new = $dest + '.new'                                                                 # built beside the old one: a failed fetch leaves the release that works
    if (Test-Path $new) {{ Remove-Item -Recurse -Force $new }}
    New-Item -ItemType Directory -Force -Path $new | Out-Null
    $out = (& $git -C $new init -q 2>&1) -join ' '
    if ($LASTEXITCODE -ne 0) {{ Fail 'release' "git init failed: $out" }}
    $out = (& $git -C $new fetch -q --depth 1 '{url}' '{commit}' 2>&1) -join ' '
    if ($LASTEXITCODE -ne 0) {{ Remove-Item -Recurse -Force $new; Fail 'release' "the fetch failed: $out" }}
    $out = (& $git -C $new checkout -q FETCH_HEAD 2>&1) -join ' '
    if ($LASTEXITCODE -ne 0) {{ Remove-Item -Recurse -Force $new; Fail 'release' "the checkout failed: $out" }}
    $have = ((& $git -C $new rev-parse HEAD 2>$null) -join '').Trim()
    if ($have -ne '{commit}') {{ Remove-Item -Recurse -Force $new; Fail 'release' "the commit fetched is $have but {commit} was expected: refused, nothing is kept" }}
    if (-not (Test-Path $dest)) {{ New-Item -ItemType Directory -Force -Path $dest | Out-Null }}
    & robocopy.exe $new $dest /MIR /COPY:D /DCOPY:D /R:1 /W:1 /NFL /NDL /NJH /NJS /NP | Out-Null           # into the folder that is already there, copying data only: files take the access that folder gives them (the worker account's, set by the layout step), which replacing the folder would lose
    if ($LASTEXITCODE -ge 8) {{ Fail 'release' "copying the verified release into place failed (robocopy exit $LASTEXITCODE)" }}
    Remove-Item -Recurse -Force $new
    $changed = $true
  }}
  Write-Output ('CT-RESULT ' + (@{{commit = $have; path = $dest; changed = $changed}} | ConvertTo-Json -Compress))
}} catch {{ Fail 'script' $_.Exception.Message }}

"""


def fetch(runner, url, commit, dest=DEFAULT_RELEASE, tools_dir=DEFAULT_TOOLS):
    """`runner(argv, input_text) -> (exit code, output)`. Returns {commit, path, changed} or raises WinToolsError with what failed and git's own words."""
    rc, out = runner(list(POWERSHELL), fetch_script(url, commit, dest, tools_dir))
    return parse_result(out)


def select_verified(url, signers, run=subprocess.run, now=time.time, timeout=120):
    """The newest `release-win-X.Y.Z` tag whose SSH signature verifies against the `signers` file (scope: docs/design/WINDOWS-UPDATE.md; fixes S28), checked HERE, before the Windows computer is touched.
    Returns {checked, tag, commit} like updatecheck.check_now, where the commit is the one the verified tag object points to. {checked, error} when the source cannot be read;
    {checked, no_signers: True} when the trust list is missing (nothing is trusted, so nothing is chosen); {checked, skipped: [tags]} when tags exist and none verifies. Lightweight, unsigned and untrusted tags are skipped and listed in `skipped` (also when a lower tag is chosen), for the caller to say."""
    stamp = int(now())
    if not Path(signers).is_file():
        return {"checked": stamp, "no_signers": True}
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}

    def git(*a):
        return run(["git", *a], capture_output=True, text=True, timeout=timeout, env=env)
    with tempfile.TemporaryDirectory(prefix="arm-winrel-") as d:
        try:
            r = git("init", "-q", "--bare", d)
            if r.returncode == 0:
                r = git("-C", d, "fetch", "-q", "--no-tags", "--force", url, "+refs/tags/release-win-*:refs/tags/release-win-*")
        except (OSError, subprocess.SubprocessError) as e:
            return {"checked": stamp, "error": str(e)[:120]}
        if r.returncode:
            return {"checked": stamp, "error": (r.stderr or "").strip()[-120:] or "could not reach the release source"}
        tags = git("-C", d, "tag", "-l", "release-win-*").stdout.split()
        tags = sorted((t for t in tags if updatecheck.TAG_RE_FOR["windows"].match(t)), key=updatecheck.version_tuple, reverse=True)
        skipped = []
        for tag in tags:
            v = git("-C", d, "-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-tag", tag)
            if v.returncode == 0:
                sha = git("-C", d, "rev-parse", f"{tag}^{{commit}}").stdout.strip()
                if SHA_RE.match(sha):
                    return {"checked": stamp, "tag": tag, "commit": sha, "verified": True, **({"skipped": skipped} if skipped else {})}
            skipped.append(tag)
        return {"checked": stamp, **({"skipped": skipped} if skipped else {})}


def choose_release(url, signers, run=subprocess.run, allow_unverified=False):
    """The Windows release to install. With a trust list (`signers` exists) only a signed tag is chosen (select_verified, `verified: True`). Without one nothing is chosen ({no_signers: True}): the caller refuses and
    names the command that creates the list, unless the person passed --allow-unverified, which uses the newest tag with `verified: False` (decision 2026-12-01: a missing list never proceeds silently; a list that exists is always obeyed)."""
    if Path(signers).is_file():
        return select_verified(url, signers, run=run)
    if not allow_unverified:
        return {"checked": int(time.time()), "no_signers": True}
    return {**updatecheck.check_now(url, run=run, platform="windows"), "verified": False}


def trust_list_steps(signers):
    """What to tell a person whose trust list is missing: the command that creates it (one line per trusted signer: a name, then the signer's SSH public key) and the explicit way past it."""
    return [f"Create the trust list with the project owner's SSH public key: echo \"release-owner $(cat OWNER_KEY.pub)\" > {signers}",
            "Or, knowing nothing checks who signed the release, add --allow-unverified to this command to continue without the check."]
