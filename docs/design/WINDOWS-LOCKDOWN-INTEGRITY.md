# Lockdown integrity on Windows (ARM-1)

Status: design only, nothing built. Linux counterpart: [LOCKDOWN-INTEGRITY.md](LOCKDOWN-INTEGRITY.md). The mechanism was tried on a Windows 11 test VM with a throwaway harness (section 6). What section 6 does not list comes from reading the code and from documented Windows behaviour and is not verified.

## 1. The threat

- The worker runs from the Scheduled Task `armada-worker` as `armworker`, a standard local account (`wintask.py`, `winlayout.py`).
- Jobs run as that same account in a Job Object, with no file or network isolation ([WINDOWS-SPECIAL-USE.md](WINDOWS-SPECIAL-USE.md)). So on Windows the lockdown must be assumed reachable by any job, not only by one that has escaped something.
- It can write `state\` (modify), including the lockdown file `state\state\lockdown`, and it writes the results repository. Its mailbox access is described in [WINDOWS-WORKER-LOOP.md](WINDOWS-WORKER-LOOP.md).
- It cannot write the armada root itself, `release\`, `tools\` or `config\` (inheritance removed; only SYSTEM and Administrators have full control). The worker's code, Python, git and configuration are already protected.
- `cli.py` gives a Windows worker no `root_file` and no `ask`, so its own file is the only lock.

Two related gaps, found by reading the code:

- Nothing writes `config\approvers` on Windows (only the Linux installer does), so a signed order cannot be verified there today.
- Without a signed order, `arm-admin unlock` and `status` run the Linux worker command over SSH. Whether either works on a Windows worker is not verified.

## 2. Mechanism: a SYSTEM "lock keeper" with a named pipe

The smallest copy of the Linux design: a root-owned record the worker can read but not change, written by a privileged process the worker can ask.

**Record.** `%ProgramData%\armada\state-helper\lockdown` (this is already what `cfg.path("helper_state")` returns). The folder is created with SYSTEM and Administrators full control and `armworker` read only, inherited by files. The parent root gives `armworker` no right to write, delete children or change permissions, so the folder cannot be renamed or replaced.

**Keeper.** A second Scheduled Task, `armada-lock`, principal SYSTEM, trigger at startup, restart on failure, no time limit, running a small module from `release\` with `tools\python`. It only knows `lock` and `unlock`, and reuses `helper.lockdown_op`, `hold`, `release` and `_clean` (these move to a module that does not import `pwd`).

**Channel.** A named pipe `\\.\pipe\armada-lock`, one bounded JSON request and one reply per connection, created with:

- an explicit DACL: SYSTEM and Administrators full control, `armworker` the mask `0x12019b` (read and write without "create pipe instance"; not `GRGW`, which lets the account add its own instance of the pipe). This replaces `SO_PEERCRED`: Windows lets no one else open the pipe;
- remote clients rejected, and "first instance" required at start, so a name already taken is a loud start-up failure;
- a deadline per connection and more than one instance, so one silent client cannot stall the others.

The worker side is `open(r"\\.\pipe\armada-lock", "r+b", buffering=0)` in place of the Unix socket in `privileged.ask`, with a time limit around it. A connect that finds every instance busy fails (`OSError`, errno 22), so the client retries for a few seconds. The server side needs a short `ctypes` wrapper; no new dependency.

The reply is never trusted on its own: after a `lock` or `unlock` the worker looks at the record file, which only the keeper or an administrator can create or remove. A program that imitates the pipe can therefore refuse or mislead a reply, not create or remove a record.

**Verifying an unlock.** As on Linux: the keeper runs `approvals.check_control` on the order against `config\approvers`, requires `action == "unlock"` and `rec["lock"]` equal to the record's `since`, refuses a `since` that `lockdown.log` shows was already unlocked, then removes the record. It needs Windows' own `ssh-keygen.exe` (the task sets that folder first on its `PATH`).

**Before registering a SYSTEM task**, the installer must check that the armada root, `release\`, `tools\` and `config\` are owned by SYSTEM or Administrators and that no other account can write them, and refuse otherwise. SYSTEM will execute code from there, which nothing does today.

### Alternatives

| Option | For | Against |
|---|---|---|
| Drop folder the worker writes and SYSTEM watches | No `ctypes` | SYSTEM would open and delete files in a folder an untrusted account controls (junctions, hard links) |
| SYSTEM task run on demand | No resident process | The task's permissions must be edited to let `armworker` start it, and the request still needs a worker-writable file |
| Only the administrator's computer, over SSH | Nothing new on the worker | The record appears when someone looks, long after the lock file can be gone |
| Windows service | The usual shape for this | Needs `pywin32` or much more `ctypes` than a task |
| Loopback TCP | Standard library on both sides | No peer identity: any local account could connect |

## 3. How it behaves

**Lock.** Unchanged `Lockdown.engage`: write the worker's file, ask the keeper to hold a record. A repeated request writes nothing. If the keeper does not answer, the worker is still locked, the file says `unsecured`, `status` says "NOT HELD", and each pass asks again.

**Check.** Unchanged: locked if either file exists; a record that cannot be read counts as locked. `cli.py` stops excluding Windows from `root_file` and `ask`. `Lockdown.held` uses `os.access`, which ignores Windows ACLs; on Windows the read error itself must decide (it already fails closed).

**Unlock, signed.** `arm-admin unlock` signs and publishes the order; the worker passes it to the keeper; the keeper verifies and removes the record; the worker removes its own file. This needs `config\approvers`: `add-worker` and `update` write it from the administrator computer's approval public key, in the same format as on Linux.

**Unlock, as administrator.** The counterpart of `sudo arm-update --unlock`: `arm-admin unlock --ssh` runs one PowerShell script as the administrator account that removes the record, then the worker's file, and appends to `lockdown.log` an `unlock` event carrying the removed record's `since`, as `helper.release` does. Without it an already signed order could be matched again. Someone at the machine can do the same from an elevated prompt. For Windows workers, every message that now names `sudo arm-update --unlock` or `arm-worker unlock` must name this instead (`unlock_command`, `cmd_unlock`, `LockHeld`, the alert's next steps).

**Upgrade.** `arm-admin update` and a repeat `add-worker` first check over SSH, as the administrator, whether either lockdown file exists. If so they stop and say to unlock first. A locked worker cannot pass the update's self-test job anyway, and this way SYSTEM never has to copy a file from a worker-writable folder, so there is no carry-over code. Otherwise the order is: swap the release, write `approvers`, create `state-helper`, register and start `armada-lock`, check it answers, start the worker. A failed step uses the existing rollback; the earlier release ignores the record and the keeper task is removed. `arm-setup uninstall` removes the task too.

**Status and tampering.** As on Linux: a record with no worker file shows "Tampering FOUND" and is written to the security log once per lockdown. `arm-admin status` must run the worker's own status over PowerShell for a Windows worker if the current route does not work there (see section 1).

**Audit.** The keeper appends each lock and unlock to `state-helper\lockdown.log`. The worker can read it but not change it.

## 4. Limits and residual risks

- No systemd and no `SO_PEERCRED`. The pipe's DACL says who may connect; it does not tell one process of `armworker` from another. Locking therefore stays open to any such process (it is the safe direction), and unlocking rests only on the signature.
- The record is held only once the keeper answers. Until then the guarantee is the same as without it.
- A program running as `armworker` can interfere with availability (keep the record file open so that removing it fails, or keep the channel busy). A failed removal must be reported as refused and leave the worker locked. Today `helper.release` lets the `PermissionError` escape, so the keeper slice must catch it.
- Administrators and SYSTEM can remove the record. That is intended, as root is on Linux.
- The keeper adds a SYSTEM process that parses input from an untrusted account. Keep it to the two operations, with size limits and no paths taken from the request.
- The security log chain head (S5) stays separate work.
- Windows 10 is an unverified target.

## 5. Testing

**With fakes, on any computer:** the lock, unlock and refusal cases through `lockdown_op` (wrong signature, wrong lockdown, already unlocked once, expired, not an unlock order, unreadable record, removal refused); `Lockdown` with a Windows-style `root_file` and a fake `ask`; request size and deadline handling with a fake pipe; the generated PowerShell for the folder, task, administrator unlock, uninstall and the locked-update refusal; the messages naming the right command.

**Still to do on a real Windows 11 machine with the built code, run as `armworker` through a task** (section 6 covers parts of 1 to 4 and 6 with a harness):

1. It can read the record and cannot write, delete, rename or re-permission it or its folder.
2. It can open the pipe with the plain `open` above; another standard account and a remote client cannot.
3. The keeper starts at boot as SYSTEM and `ssh-keygen -Y verify` accepts a real order signed on a Mac or Linux computer (line endings in the signature file included).
4. A tripped guard leaves a record; deleting the worker's file keeps it locked and shows tampering.
5. Signed unlock and administrator unlock end to end, over Direct.
6. A silent client does not block a second lock request.
7. Update from the current release, a rollback, and uninstall.
8. The ownership check on a root folder that a standard user created first.

## 6. Results from the test VM (harness, not product code)

Windows 11 build 26300. A temporary standard account and a second one, a temporary SYSTEM task running a test pipe server, and a scratch folder with the access rules of section 2; all removed afterwards. The harness called the real `alerts.Lockdown`, `helper.lockdown_op` and `approvals.check_control` from main, with Python 3.13 (embeddable).

| Check | Result |
|---|---|
| Account reads the record | Allowed |
| Account writes, appends, deletes, renames or replaces the record; creates a file in or renames its folder; writes the log; grants itself access | All denied |
| Account writes `approvers` or the code | Denied |
| Account deletes its own lockdown file | Still locked, tampering flagged |
| Second lock request | Accepted, record unchanged |
| Unlock with another key, for another lockdown, expired, a cancel order, or junk | All refused |
| Good order signed on a Mac, verified by `ssh-keygen` running as SYSTEM | Unlocked |
| Unlock while the account holds the record open | `PermissionError` (WinError 32), stays locked |
| Second standard account opens the pipe | Denied |
| Three silent clients connected | Next request answered in 0.06 s |
| Several connects back to back | Some fail as busy; succeed on retry |
| Account creates its own pipe instance | Allowed with `GRGW`, denied (error 5) with `0x12019b` |
| Plain `open()` with the `0x12019b` DACL | Works |

A new account's task does not start until it has "log on as a batch job"; `winlayout.py` already grants this to `armworker`.

Not verified: start at boot after a reboot, a remote client, the real `%ProgramData%\armada` layout and its ownership check, the first-instance failure when the name is taken, a job over Direct end to end, administrator unlock, update, rollback, uninstall, current `status` and `unlock` behaviour on a Windows worker.

## Open questions

| # | Question | Recommendation |
|---|---|---|
| 1 | Keeper as SYSTEM, or a dedicated administrator account? | SYSTEM: no password to set or keep |
| 2 | Accept a `ctypes` named-pipe server? | Yes; the drop folder is less code but riskier |
| 3 | May `add-worker` and `update` write `config\approvers`? This also turns on signed approvals, cancel and kill for Windows | Yes |
| 4 | Refuse to update a locked worker instead of carrying the lock over? | Refuse |
| 5 | If the keeper cannot be registered, install without it? | No: fail with the real error |
| 6 | Should the keeper also hold the security log's chain head (S5)? | Not now |

Suggested slices: (1) `approvers` plus the Windows unlock and status routes; (2) the keeper, its folder and the worker's client; (3) update, uninstall and the real-machine tests.
