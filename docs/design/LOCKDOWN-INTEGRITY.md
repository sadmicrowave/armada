# Lockdown integrity: un-locking must need something the worker cannot forge

Status: built (the owner accepted the answers at the end). Finding P2 (pentest ARM-4); related S5 (the security log can be truncated).

## The problem

The lockdown is one file, `<state>/lockdown`, owned by the worker account. `Lockdown.locked()` (`src/armada/alerts.py`) reads it and nothing else. Anything running as the worker account can `rm` it, and the worker then runs jobs again with no signature, no `arm-admin unlock` and no trace. Confirmed live: after the delete, `arm-admin status` said "NOT LOCKED" and the step service carried on. The one real unlock path, a signed `unlock` order (`Worker._carry_out`, `approvals.check_control`), is bypassed by the delete.

The threat is a taken-over worker account (or a job that escaped its jail and reached `<state>`). A job inside the bubblewrap jail does not see the state folder; the unshare jail did (S1, since fixed).

## The smallest change: a root-owned copy that only a signed order can remove

The root helper already exists for this kind of job: it checks the administrator's signature against the root-owned `approvers` file and keeps root-owned state in `<state_root>-helper`.

1. **Engage.** When the worker trips the guard it still writes `<state>/lockdown` (so nothing else changes), and also asks the helper over its socket for `{"op": "lock", "record": ...}`. The helper accepts this from the worker's uid with no approval (locking is always safe), and writes `<state_root>-helper/lockdown` (root, 0644, written whole and never over an existing one).
2. **Check.** `Lockdown.locked()` returns locked if EITHER file exists. The worker can read the root file but cannot delete or edit it. Deleting its own file changes nothing.
3. **Unlock.** `Lockdown.clear()` (already reached only from `_carry_out` for a signed order, and the local `cmd_unlock`) sends `{"op": "unlock", "order": <signed control text>}` to the helper. The helper verifies the signature with `approvals.check_control` against the root-owned `approvers` file, checks `rec["lock"]` equals the `since` in the root record, then removes the root file. Only then does the worker remove its own copy. Root on the machine uses `sudo arm-update --unlock`.
4. **Audit.** The helper appends each lock and unlock to a root-owned log (the S5 truncation then no longer decides whether the worker is locked).

## Alternatives

| Option | For | Against |
|---|---|---|
| Root path unit copies the file when it appears | No protocol change | Asynchronous: a worker that deletes the file straight after tripping can win the race; still needs a root service per install |
| `chattr +i` on the lockdown file | One command | Needs root to set, so the same helper call; not on every filesystem |
| Re-derive lock state from the security log | No new files | The log is worker-writable and truncatable (S5); needs a root-held chain head first |
| Publish the lock to the results repository and have clients refuse | Already half there (`security.json`) | Direct has no repository; the client gate does not stop the worker running what is already queued |

## Decisions

1. Every worker runs the helper's socket, with or without a root-level action. The units were already installed everywhere; only the condition went.
2. Root on the machine may unlock without a signed order, with `sudo arm-update --unlock`. `arm-worker unlock` always runs as the worker account, so it cannot be that route and now says so. `arm-admin unlock` over SSH and the tripwire test use the root command.
3. A missing worker-owned file beside a root record is shown by `status` as tampering and written to the security log once per lockdown.
4. The helper does not hold a chain head for the security log (S5): separate work.

## As built

- The worker asks for a lock with a datagram on `/run/<name>-helper-lock.sock` (`helper-lock.socket`, 0660 root:worker) and looks for the root record; the helper's stream socket is the fallback. After an upgrade installed by the old update tool, the registry sync writes these two units from the installed release.
- The record's `since` is the time root took it, not a value from the request.
- The root record is `<state_root>-helper/lockdown` (0644, folder 0711 so the worker can open it by name only). The helper's own log is `lockdown.log` there. A repeated lock request writes nothing. A signed order does not remove a `since` that was already unlocked once.
- A folder from an earlier release that the worker cannot enter counts as "no record": only root can have made it so.
- If the helper does not answer when a lockdown starts, the worker is still locked, `status` says the record is not held, and each pass asks again.
- Upgrade: the registry sync starts the sockets and copies an existing lockdown once.
- Rolling back to an earlier release: it ignores the root record.

## Scope

The root-held record is Linux only for now. The security log is separate work.
