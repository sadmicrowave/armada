# Updating an installed Windows worker (design, 2026-11-30; built end to end with fakes; scripts checked on the Windows 11 VM; a full real update waits for a published release-win tag)

**Goal.** An installed Windows worker is brought to the newest `release-win-X.Y.Z` release from the administrator's computer, only to a release whose tag is signed by a key the administrator trusts, with the old release kept until the new one has proved itself.
**Done when (whole feature).** On the real Windows 11 VM: `arm-admin update --worker NAME` fetches and swaps the release, restarts the task, runs a self-test job, and either reports success or puts the previous release back; a second run says "already current"; a tag with no or an untrusted signature is refused before the Windows computer is touched.
**Not in scope.** Windows 10, a reboot test, GitHub transport, changing the worker's configuration or registry (the first install writes them; a release that needs a new key in them says so and is refused here), updating the tools (git, Python).

## Who runs it
The administrator's computer, over the same SSH PowerShell transport as `arm-setup add-worker` (`wintools.ssh_runner`). The Windows computer never decides what to install and never fetches a tag: it is told one commit id and checks it got exactly that. A Windows worker has no sudo, no `arm-update` wrapper and no timer, so there is no worker-side "signed-tags" mode (open question 1).

## Choosing the release (fixes S28)
1. This computer makes a throw-away bare repository, fetches `refs/tags/release-win-*` from `updates.source`, and for each tag, highest version first, runs `git verify-tag` with `gpg.format=ssh` and `gpg.ssh.allowedSignersFile=<client home>/allowed_signers`: the same check the Linux path uses on the worker (`update.fetch_release`).
2. A tag that is lightweight, unsigned or signed by a key not in that file is skipped and named ("ignoring release-win-0.2.0: not signed by a trusted key"). The first tag that verifies wins; its commit is `git rev-parse tag^{commit}` of the verified object, never taken from `ls-remote` text.
3. **Decision 2026-12-01 (supersedes the 2026-11-30 loosening):** with no `allowed_signers` file nothing is installed: a loud warning says the release was not checked and names the command that creates the list (refusal `win.release.no_trust_list`). `--allow-unverified` (on `arm-admin update` and `arm-setup add-worker`) is the only way on; the output then says "not verified". A list that exists is always obeyed: no tag that verifies, no install (refusal `win.release.none_trusted`). `ARM_WINDOWS_RELEASE_COMMIT` is also stated as "not verified".
4. Downgrade: a verified tag whose version is lower than the installed release is refused unless the administrator names it (`--rev`, later). The Windows worker records the installed tag and commit in `config\installed-release` (open question 3).
5. Used by `add-worker` as well as by update, so the first install is verified the same way.

## Swapping safely
`winrelease.fetch` already builds the new release beside the old (`release.new`), checks the commit, and copies it **into** the existing folder with `robocopy /MIR /COPY:D`, so the worker account's access is kept. For update the order is:
1. Verify the release (above) and read the installed commit; if equal, say "already current" and stop.
2. Fetch the new release to `release.new` and verify its commit (no change to `release` yet).
3. Keep the old release: copy `release` to `release.previous` (robocopy, replacing any older `.previous`).
4. Stop the task (`wintask.stop`), which ends the worker and its process tree.
5. Copy `release.new` into `release`, write `installed-release`, run `wintask.ensure` (re-registers only if the task definition changed), `wintask.start`.
6. Self-test (below). Success: remove `release.new`, keep `release.previous` until the next update. Failure: stop the task, copy `release.previous` back into `release`, restore `installed-release`, start the task, and report the real error plus "the previous release was put back".

## Self-test
The Linux path runs `sys-status`; Windows uses its `win-status` job (class in the `windows-core` pack, `tier: auto`), sent through the real mailbox and read back, as `first_job` does in `winsetup`. Success is a result with status `ok` after the restart within the wait (default 120 s). The release's own `python -m armada.cli help` is run first as the worker account's environment would, which catches an import error without waiting for the loop.

## A job running during the update
Stopping the task ends the running job with its Job Object (kill on close). So: the administrator's computer reads the worker's published state first; if a job is running, the update waits for it to finish (up to a limit, default 10 minutes) and then says it did not wait longer and leaves the worker alone, unless `--now` is given, in which case the job's result will be "interrupted" and the client resends it (single-job devices: one job, one result, see project notes). Jobs queued but not started are untouched: they are in the mailbox, not in the release folder.

## How `arm-admin update --worker` reaches a Windows worker
`update` already looks up the release once and lists every device. For a Windows worker the roster row says "Windows: verified release-win-X.Y.Z (current / will update / left alone)", the question is asked per worker, and a Windows worker's own version comes from its `installed-release` read over SSH (the published state does not carry the release yet). `arm-admin apply` for a Windows worker refuses as today and says to use `update`. Needs: the worker's SSH user and port from its client configuration, and the Windows administrator account's key login (no password prompt exists on Windows).

## A mixed fleet
Linux and Windows are two release lines (`release-X.Y.Z`, `release-win-X.Y.Z`), looked up separately, each verified against its own trust path (Linux on the worker, Windows on this computer, one shared key list is allowed). The banner and roster count them separately; a Windows line with no signed tag leaves Windows workers alone and does not stop Linux ones. The exit code stays the worst result.

## Build order
1. **Built:** release choice (`winrelease.choose_release`: signed tag when the list exists, nothing chosen when not, unless --allow-unverified), used by `arm-setup add-worker` and by update.
2. **Built:** the update step (`winupdate.update`): read the installed commit, stop the task, keep `release.previous`, fetch the commit into place, start the task, self-test (`winupdate.selftest`: `win-status` through the real mailbox), restore on any failure. `winupdate.wait_until_idle` waits (default 10 minutes) for a running job, else the worker is left alone and says so.
3. **Built:** `arm-admin update` for Windows workers (`cli.update_windows_worker`, `update_plan` says "windows"): one worker or a fleet, its own lookup of the Windows line, asked per worker, counted in the roster and the summary, `--check` reports only.
4. **Verified on the Windows 11 VM (2026-11-30):** the installed-commit, keep-a-copy and put-it-back scripts (against the earlier-named install the VM still has). **Not verified on a real machine:** stop and start of the task through an update, the fetch step on an update, the self-test after a restart, a rollback that actually fires, the VM running the renamed `armada` layout. A full run needs a published `release-win` tag that holds this code and an `armada` install on the VM.

## Open questions
1. Should a Windows worker ever update itself (a scheduled task that verifies on the Windows computer)? It would need `allowed_signers` kept on the worker and a path for the worker account to write the release folder, which it deliberately cannot. Assumed: no, administrator-run only.
2. Where does the trust list live on the administrator's computer? Assumed `<client home>/allowed_signers`, shared by every Windows worker; per-worker lists and reuse of the Linux server's file are alternatives.
3. Is a recorded `installed-release` file enough for downgrade protection, or should the tag's signed content carry a minimum version?
4. (Decided 2026-12-01: a missing list refuses unless --allow-unverified, see above.) Should the unverified fallback warn on every run, or once per worker?
5. Wait-for-job limit is 10 minutes and there is no `--now` yet (a running job always means the worker is left alone): confirm.
6. Does the self-test need an approval on Windows (`tier` is always `approve` in the design, but `win-status` is `auto` today)?
7. Windows 10 is unverified (the same one line as elsewhere).
