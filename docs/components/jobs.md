# Jobs: the life of one job

## In plain words

A job is a small file that says "run this class of work with these inputs". You send it with `arm-run submit`. Within a minute the worker
notices it, checks it against its list of allowed classes, and does one of three things: **refuses** it (with a plain reason), **holds** it for your
approval, or **queues** it. Queued jobs start when the machine has room: not too many at once, not too busy, not too hot. When a job finishes, its
output is checked, trimmed to what the class says may leave, and published for you to read with `arm-run result`.

Some classes run on their own (`auto`). Others always wait for you (`approve`): you read exactly what would run, then approve it. A job you are
testing for the first time (a *profile run*) always waits.

## Technical specification

### The job file

JSON at `jobs/<id>.json` on the queue repository's `jobs` branch.

| Field | Meaning |
|---|---|
| `id` | lowercase letters, digits and dashes, 4 to 64 characters, equal to the file name |
| `class` | a class in the installed registry |
| `params` | the class's declared parameters, each checked against its type (`enum`, `int [lo, hi]` or `regex`, fully anchored); unknown or missing ones are refused |
| `created` | ISO timestamp with a time zone; a job older than 24 hours, or more than 5 minutes in the future, is refused (replay protection) |
| `files` | optional small text files for classes with `accepts_files`; plain relative names (no dot-names so a job cannot plant a settings file), bounded count and size |
| `manifest`, `snapshot`, `blobs` | instead of `files`, for a worker that publishes `cache`: the folder as `{path: {sha256, size, mode}}`, the SHA-256 of that list, and only the files the worker lacks as `{sha256: text}` (see "Repeat runs") |
| `argv`, `what`, `expect`, `est_*`, `packages`, `flags` | for a profile run: exactly one command as an argument list, what it does and what is expected, and honest estimates |

Commands are **argument lists built from the class's template**; there is no shell and no string interpolation.

### Passes

| Pass | When | What it does |
|---|---|---|
| `fetch` | timer, default every 5 s | pulls both repositories, publishes anything pending, snapshots each new job file once, validates, and rejects, holds or queues it |
| `step` | timer, default every 5 s | starts queued jobs oldest first while capacity, load and temperature allow, and never while locked down |
| `exec <id>` | started by `step`, one process per job | runs the job, measures it, shapes and scans the output, publishes the result |

### Smart sleep

A worker with nothing to do stops asking GitHub every pass. The timers still fire every `schedule.fetch_s` seconds (a pass that skips costs almost nothing), but once nothing has been queued, running or waiting (for approval, say) for `schedule.idle_after_min` minutes (default 10), the fetch pass only really runs every `schedule.idle_fetch_s` seconds (default 90). After `schedule.sleep_after_min` minutes with nothing to do (default 120) it goes into **sleep mode**: the fetch pass only really runs every `schedule.sleep_fetch_s` seconds (default 300, five minutes; `0` means no sleep mode). Any work ends the idleness at once and the normal pace returns: a queued, running or waiting job, a lockdown (so a signed unlock is seen quickly), or a new job found by one of the slow checks. The cost is that a job sent to an idle worker waits at most `idle_fetch_s` seconds before it is noticed; a job sent to a sleeping worker waits at most `sleep_fetch_s`, and then the worker is active again (every `schedule.fetch_s`, default 5 s). `idle_fetch_s = 0` turns smart sleep off, sleep mode included. `arm-admin wake` ends idle or sleep at once without waiting. `status` says whether a worker is active, idle or asleep and how often it is asking.

### Status values

`rejected` (refused, with a note) · `awaiting_approval` · `queued` · `running` · `ok` · `error` · `quarantined` (output withheld by the guard) ·
`killed` (stopped by a limit or by you) · `cancelled` (never started) · `needs-environment` (the job did not run: the worker could not fetch its packages; send it again). A job in `awaiting_approval`, `queued` or `running` has no final result yet.

### Admission

- Each class has a `cost` (`light` 1, `medium` 2, `heavy` 4 capacity points). Running jobs may add up to `hardware.capacity`; a heavy job takes a capacity-4 machine alone.
- A job is not started while the 1-minute load is above `hardware.max_load` or the hottest core is above `hardware.max_temp_c`, and a class may set its own `max_temp_c`.
- While the worker is locked down, `fetch` does not process jobs at all.

### Approval

`tier: approve` classes, profile runs, and any class a policy rule says needs approval wait. `arm-admin approve` shows the job, computes the SHA-256 of the
job file it showed you, and sends `approve <id> --sha256 <digest>`. The worker approves only if its own snapshot has that digest. `arm-admin review` records
what you saw, so `arm-admin approve --all` can approve several jobs at once, but only those that are unchanged since you viewed them.

### Execution limits

A fixed program search path (never the worker's home), a hard timeout (`timeout_s`, never more than an hour), memory (`max_rss_mb`), disk (`max_disk_mb`), a
cap on the size of any one file written, and no network unless the class declares `network: true` (which also forces approval under the core policy).
Every job runs inside a **jail** ([security](security.md)): its own process tree and host name, system folders read-only, only its own work folder writable, an empty temporary home, and none of the install's configuration visible. A job whose class does not declare `network: true` also has no network. If the jail cannot be built, the job is **refused**, never run unjailed (`isolation.require_netns`).

### What is published

Only the fields the class declares (`output_keys`), capped in length; for a failed command only its error lines, never stack traces. The full output of a
failed command stays on the worker (mode 0600, 30 days) and is read with `arm-admin output <job>`; a succeeded command's output is kept too, for 7 days by default (see *Full output*). Before anything is published it is scanned by the guard
([security](security.md)).

### Packages

A class (or profile run) may list `apt:`, `npm:` or `pip:` packages. They must be pinned to an exact version unless the install turns pinning off, are fetched
into an environment with install scripts disabled, and never put on the search path of other jobs.

**Environments (npm and pip).** One environment per package set (a hash of the sorted pinned packages and the worker's OS release), so two classes with the same packages share it.
It is built unprivileged on the first run, reused after, and stamped on every use. It is **removed when not used for `packages.keep_days` days** (default 30; exactly that many is kept), and
**rebuilt on the next run**: the result then says "the packages for this class were rebuilt (unused for N days); this run took X s longer". The rebuild has its own limit (15 minutes) and is not charged to the job's
time limit. An environment a job is using is never removed (each job holds a lock; the cleanup pass skips it and says so in the worker's log). Under disk pressure (free space below the reserve) the least recently
used environments go first, then the file cache. A profile run builds the same environment, so an adopted class starts warm. apt packages are still installed for real, as root, when the registry is applied; what armada
installed is written to `<state>/apt-manifest.json` (a package that was already on the machine is never listed). Apt packages left by classes that no longer exist are **reported** in the worker's log and
`arm-admin workers` (name and size). `sudo arm-update --remove-packages` on the worker lists what it would remove (a dry run); add `--yes` to remove. It only touches packages in the manifest, keeps any a remaining class still lists or another installed package needs (it says which and why), and with no manifest removes nothing. An older worker keeps its 7-day per-job folders and its root-installed npm and pip packages.

## Repeat runs: only what changed is sent

A worker that keeps files by hash (its `registry.json` says `cache: {version: 1, epoch}`) takes a folder as a **manifest**: every file's relative path, SHA-256, size and mode (`644` or `755`), and the **snapshot id**, the SHA-256 of the sorted list. `arm-run submit` sends the manifest of the whole folder and, in `blobs`, only the files it does not believe the worker holds. The first run sends everything; an unchanged re-run sends the list only; one changed file sends one file; a deleted or renamed file sends nothing (the worker already holds the content). The card says which: `Sent` and `Already on the worker`. Direct and GitHub work the same way: neither needs a question and an answer.

- **Text only.** A file must be valid UTF-8 (read and written byte for byte: a CRLF file stays CRLF). A binary file is reported as `files.not_text` and stops the job unless `--send-incomplete`; the job is JSON text, and `returns: patch` is text-only too.
- **The worker's cache** is `<state>/filecache/` (0700, its own account), a store of file contents by SHA-256, least recently used first, within `cache.max_mb` (unset: the smaller of 2048 MB and a quarter of the free disk). The worker computes every hash itself; a file sent under another hash refuses the job (`files.cache.hash_mismatch`), and every read is checked again. A job gets **copies** in its own folder and can never change the cache. A file a waiting job needs is never evicted; below the disk reserve everything else goes.
- **Limits.** One job still carries at most what `limits.files` allows for what it sends (the per-file size, and the delta). A whole folder has its own caps, `limits.files.snapshot_count` (5000) and `snapshot_total_kb` (50000). A folder over them is sent the old way.
- **A reset worker.** This computer keeps, per worker, a list of hashes it sent (never content). A new `epoch` from the worker empties it, so everything is sent at once. If the guess was wrong anyway, the worker leaves the job as `needs-files` and says how many files it lacks; `arm-run submit` (while it waits), `arm-run result` and `arm-run jobs` send exactly those, and the job runs with no new approval (the approved job file pins every file by hash). If a file changed on this computer since, the job is refused with `files.cache.source_changed` and the command to send it again; `--resend-all` sends every file whatever the guess.
- **Never a silent wrong result.** A file that is missing or damaged when the job starts is `files.cache.damaged`: the job does not run.
- **Updating.** A worker older than this release publishes no `cache`, and gets the whole set as before. Update it with `arm-admin apply`.

### Known problems

| Problem | What you see | What to run |
| ------- | ------------ | ----------- |
| The worker was reset or cleared old files | status `needs-files`; the missing files are sent | `arm-run result JOB` |
| A file changed after the job was sent | `files.cache.source_changed` | the same `arm-run submit` with `--resend-all` |
| A file kept on the worker was damaged | `files.cache.damaged`, job not run | the same `arm-run submit` with `--resend-all` |
| An older worker | the whole set is sent each time | `arm-admin apply` |
| Packages removed after a long idle time and the worker is offline | status `needs-environment`, `env.rebuild.failed` with the tool's own error; the job did not run | send the job again once the worker reaches the package servers |
| A rebuild ran out of its own time (15 min) | `env.rebuild.timeout`; the job did not start | send it again |
| Not enough free disk to rebuild | `env.rebuild.no_space` with the sizes | free disk on the worker, or lower `packages.keep_days` |
| Binary files in the folder | `files.not_text` | leave them out with `--exclude` |
| A worker cannot be asked in the review (unreachable, silent, locked, older release) | the card "Workers that cannot be asked now" names it with the reason | fix it (`arm-admin apply --worker NAME` for an old release), then `arm-run offload review` again |
| The review's test run does not fit, runs out of time, is not approved, or no result arrives in time | the closing card names the worker with the tool's own reason or the command to read it later | `arm-run result JOB --wait`, or `arm-run offload profile` again with a longer `--timeout-s` |
| The remembered review answers file is damaged | the note `review.answers.unreadable`; the answers start again | none |

## Files a class was profiled with

When a profiling run is sent with `--dir`, `--include`, `--exclude` or `--file`, the packaging (folder, patterns, files, relative to where the command was typed) is kept on this computer. `arm-admin adopt` writes it into the proposed class as a `submit:` section (`dir`, `include`, `exclude`, `files`). The worker never acts on it; it only publishes it. `arm-run submit CLASS` then packages the same files when no `--dir`, `--file`, `--include` or `--exclude` is given. Anything typed wins, `--no-pack` sends none, and a recipe with an absolute folder or `..` (also in an `exclude` pattern) is refused (`pack.recipe.unsafe`). A folder outside the one you were in is not saved, and the profile output says so. The command and its working directory are the class's own `run:` and the root of the sent folder (the worker runs the command at the root of what was sent, so `dir` is the working directory); the environment is the class's `packages:`.

A worker older than this release does not know `exclude` and refuses a registry that carries it (`submit may only set dir, include, files`): update the worker first, then adopt.

### Which files go (any folder, git or not)

- **A git folder:** tracked files plus untracked files that are not ignored, never `.git`.
- **Not a git folder:** the default rules (hidden files and folders, build output and dependency folders; the language templates when a marker file such as `package.json` is present) **plus the folder's own `.gitignore`**, nested ones too, matched by git's own matcher. A `.gitignore` only ever *adds* to the defaults: a `.gitignore` that forgets `node_modules` does not send it.
- **`--include`** narrows to what the command needs; **`--exclude`** removes more and wins over `--include`. Every file left out is listed, with the rule that decided; a hidden or skipped file is sent only when `--include` names it.
- **Secrets are unchanged:** names and text that look like secrets are held back, whatever the rules say.
- **Nothing left to send** (a `.gitignore` of `*`, an `--include` that matches nothing) is refused with the deciding rule (`files.dir.empty`) before anything is sent.

### What this folder seems to need (environment markers)

`arm-run offload profile --dir D` reads the top of the folder (read-only, on your computer, links and files over 1 MB not followed) and **proposes**: `requirements*.txt`, `pyproject.toml`, `setup.cfg` (`apt:python3`, `apt:python3-pip` and the `pip:` pins), `package.json` with `package-lock.json` (`apt:nodejs`, `apt:npm` and the `npm:` pins taken from the lock file), `Makefile` (`apt:make`, and what its first target calls, shown for you to check). `Cargo.toml` and `go.mod` are reported as not installable on a worker yet; nothing is invented for them. A dependency without an exact pin is listed as "needs a pin", never guessed. **Nothing is installed by a proposal:** you add the pinned packages to the run with `--use-detected-packages` (the card prints the exact command), the profiling run still needs your approval, and adopting the class asks once as before. More than 8 packages is reported, never cut short (`packages.markers.too_many`).

### Full output

A failed command's result says how much was cut and the one command that reads the rest: `only the error lines were sent; the full output is on WORKER: read it there with arm-admin output JOB`. A job that succeeded keeps its output too, for a shorter time (below).

**Kept output of a job that succeeded**

- **What and where:** the output of a command that ended well, in the worker's own output folder (folder 0700, file 0600, the same place as a failed command's), never in the results repository. The result's note says so and gives the command: `the full output is kept on WORKER for 7 days: read it there with arm-admin output JOB`.
- **How long and how much:** 7 days by default (`output.keep_days`). One job keeps at most 256 KB (`output.max_job_kb`); a longer output keeps its beginning, and both the result's note and `arm-admin output JOB` say how many characters were cut. All kept output of succeeded jobs together stays within 100 MB (`output.max_total_mb`): the oldest is dropped first.
- **Expired or never kept:** `arm-admin output JOB` says there is none, and that it was never kept, has expired (failed: 30 days, succeeded: `output.keep_days`) or was dropped to stay within the size limit.
- **Turn it off:** `arm-setup install --set output.keep_days=0` keeps none (files already kept go at the next clean-up).
- **Security:** it is stored only after the output guard has cleared the full output, with the same rules as a published result. A result the guard withheld (a hit or a decoy) is quarantined as before and nothing of it goes into this folder. A class that declares `output_keys` publishes only those fields, so nothing beyond them is kept either.

## Adopting a profile result automatically

At a terminal, `arm-run result` of a profile run whose verdict is `fits` adopts it right away: it runs `arm-admin adopt JOB --tier T --yes` on this computer, so the class is added to the registry and installed with **your own approval key**. A light or medium class is adopted with tier `auto` (it runs as soon as it is submitted); a heavy one is adopted with tier `approve` (it waits for your OK each time it runs). Each result is offered once, whatever came of it, and never in a pipe or script. Switch it off with `offload.auto_adopt = false` (`arm-setup install --set offload.auto_adopt=false`); then `arm-admin adopt` is yours to run. The tighter conditions (who or what may trigger it) belong to the AI layer and are on the backlog.

## How long a profile run may take

A profile run's time limit is not a fixed number. It is **your estimate x this worker's speed factor x the margin (3)**, never below 30 s:

- **Your estimate** is the `--est-time-s` you already give.
- **The speed factor** starts at 1. The install times four steps that depend only on the computer (compile, import, hash, git) and compares them with a reference table recorded on our own fleet (`scripts/record-calibration`); that gives a first factor. Every profile run that finishes cleanly then moves it toward what it showed (its measured seconds over your estimate), by at most a doubling per run, ignoring a run far from the others.
- **The owner's ceiling** (`max_timeout_s` of `profile-run`) applies only on a computer whose purpose is `shared`. A dedicated computer is limited by memory and heat, not by a fixed time.
- **A run that only ran out of time** is reported as `needs-longer`, not `does-not-fit`, so it is never recorded as an exclusion. The result shows the next limit (double, up to a shared computer's ceiling) and the exact command to send it again.

`arm-admin workers` and the worker's own `status` show the line, for example `estimate x 1.59 x 3; no ceiling; from install, 4 of 4 steps + 2 profile runs`. The worker also publishes it as `profile_time` in `registry.json`, which `arm-run offload profile` checks a `--timeout-s` against before sending.

