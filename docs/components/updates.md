# Releases and updates

## In plain words

The worker's software is installed from the project's public repository, **only when you say so** (or, if you choose, only from releases signed by a key you trust). `arm-admin diff`
shows what would change, flagging anything that runs as root. `arm-admin apply` installs it, checks the worker still works by running a real test job, and offers to go back to the previous
version if it does not. A new version never replaces working files in a half-finished state, and a change to the worker's services is kept only if a test proves jobs can still run under it.

Your own job classes live in your private repository, separate from the project, so updating the software never touches them.

## Technical specification

### The update tool

`sudo arm-update --rev <commit>` · `--verified` · `--local <release checkout> <commit>`. The wrapper (`/usr/local/sbin/<name>-update`) runs from `/` with a cleared environment and a fixed
`PATH` and `PYTHONPATH`, then `python3 -m armada.update`.

| Mode | Source | Allowed when |
|---|---|---|
| `--rev <commit>` | a bare clone of `updates.source` kept on the server | the commit is on `updates.branch` (an unmerged or abandoned commit cannot be installed) |
| `--verified` | the newest tag named `release-*` whose signature verifies | the tag is signed by a key in `<config>/allowed_signers`; unsigned or untrusted tags are skipped and said so |
| `--remove-packages [--yes]` | the installed registry and `apt-manifest.json` | lists, or with `--yes` removes, apt packages armada installed for classes that no longer exist ([Packages](jobs.md#packages)) |
| `--local` | a checkout you give it | used by the wizard and tests |

The release is exported with `git archive`, so no `.git` folder, hook or config comes with it.

### What an install does, in order

1. Render every generated file from the configuration and **fail closed** before writing anything if any value does not match its pattern.
2. Write each file atomically (a temporary file in the same folder, then a rename) with its mode: the `armada` package into `<code>/lib/armada`, the wrappers, the systemd units, the packs the configuration names into `<config>/packs/`, the sudoers rule (checked with `visudo` first and never installed unchecked), and
   the IPv6 sysctl file when `network.ipv6 = "disabled"` (removed, and the setting restored, when enabled).
3. Remove files the new release no longer has, in `lib/armada` and in the packs it ships, so a renamed module cannot leave stale code behind. Packs it does not ship are left alone.
4. If a unit file changed, run the **sandbox test** against the new step unit: transient units carrying exactly those settings start the dispatcher, build a no-network namespace, write the state and home folders,
   reach the repositories over SSH, read the sensors, log and read the package database. If anything fails, the previous unit files are put back, nothing is reloaded, and the revision is not recorded.
5. `systemctl daemon-reload`, then record the installed revision in `<config>/installed-rev`.
6. Install the registry: compose packs and your registry, validate, install packages first, keep `registry.yaml.previous`, write ([packs](packs.md)).

A second install of the same release changes nothing and does not re-test or reload.

### Update modes

`updates.mode = "manual"` (default): you run `arm-admin apply`. `"signed-tags"`: the `update` timer (every `schedule.update_min` minutes) runs `--verified`.
Pushing to the repository alone can therefore never change what runs on the worker in that mode.

### Rolling back

`arm-admin apply <previous commit> --no-verify` installs an older revision. The registry is recomposed from the packs and the queue repository's current `main`; to undo a registry mistake, revert it on `main` and apply again.
`registry.yaml.previous` is the last registry that was replaced.

### Cutting a release

Releases are commits on the release branch; a signed release is an annotated tag `release-<version>` signed with an SSH key whose public half is in `allowed_signers`
(`git tag -s` with `gpg.format = ssh`). The project's release process is described in `CONTRIBUTING.md`.

## Knowing a newer release exists

A release is a tag named `release-X.Y.Z` in the project repository (`updates.source`), made with `scripts/release X.Y.Z` (it bumps the version, commits, and tags with the notes, signing the tag if you ask; it never pushes). Two things look for them:

- **A quiet banner.** After a `arm-run` or `arm-admin` command, on a terminal, one dim line says that a newer release exists (`A newer release is available: release-0.2.0 (this computer has 0.1.0; the worker is on a different release). See what changed and update: arm-admin update`). It is read from a cache, so a command never waits for the network; the cache (`~/.armada/update-check.json`) is refreshed at most once a day by a detached background process (`git ls-remote --tags`: nothing is cloned or downloaded). The banner appears at most twice a day, never when output is piped or with `--json`, and is switched off by `updates.check = false` or the environment variable `ARM_NO_UPDATE_CHECK`. Nothing is installed by it.
- **`arm-admin update`.** Looks now, shows the release's notes, and asks. Saying yes to "update this computer" fast-forwards your checkout to exactly the release tag's commit (a checkout with uncommitted changes, or with commits the release does not contain, is refused and left alone; a pip-installed copy is reinstalled from the tag). Installing it on a worker is a separate question for each worker, because it logs in and needs that worker's sudo password: it runs the same `apply`. With several workers the release is looked up once, what changed is shown once, a card first lists the devices it would touch (this computer, then each worker and whether it will be updated, is already current or is left alone), this computer is updated once, then each worker in turn, and one card says how each went (a worker that fails or is declined does not stop the others; the exit code is the worst). `--worker NAME` narrows it to one. An installed Windows worker is updated by its own step (see below). `--check` only reports. A worker set to `updates.mode = "signed-tags"` installs a new release by itself, but only if the tag's signature checks against the keys you trust.


### Windows workers

A Windows worker has its own release line, tags named `release-win-X.Y.Z`, which the Linux check never sees. This computer, not the Windows computer, chooses the release. If you keep a list of trusted keys in `allowed_signers` in your client folder, only the newest tag whose SSH signature checks against it is used (an unsigned tag, or one signed by a key you do not list, is skipped and named; if none verifies nothing is installed). With no such list nothing is installed: the command prints a plain warning that the release was not checked, names the command that creates the list, and stops. To go on without the check you must say so with `--allow-unverified` (on `arm-admin update` and `arm-setup add-worker`); the output then says the release was not verified. The Windows computer then fetches exactly the chosen commit and refuses any other. A list that exists is always obeyed, and `--allow-unverified` never skips a bad signature, only a missing list. `ARM_WINDOWS_RELEASE_COMMIT=<commit>` installs a given commit for testing and is also reported as not verified.

`arm-admin update` (and `--worker NAME`) updates an installed Windows worker by its own step: it shows the installed and the latest release and asks per worker; waits for a running job to finish (up to 10 minutes, else leaves the worker as it is); stops the worker task; keeps a copy of the working release; installs the new one; starts the task; sends a test job through the mailbox and waits for it to come back; and if the install or the test fails, puts the kept copy back and shows the real error. `--check` only reports. A Windows worker already on the chosen commit is counted as current.

Status: the update step is tested with a fake Windows computer, and its read, keep-a-copy and put-back scripts were run on a real Windows 11 computer. A full update on a real worker has not been run yet: it needs a published `release-win` tag that holds this code. Plan and open questions: `docs/design/WINDOWS-UPDATE.md`.
