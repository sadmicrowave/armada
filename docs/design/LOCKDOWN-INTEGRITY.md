# Lockdown integrity: un-locking must need something the worker cannot forge

Status: design only, not built. Finding P2 (pentest ARM-4); related S5 (the security log can be truncated).

## The problem

The lockdown is one file, `<state>/lockdown`, owned by the worker account. `Lockdown.locked()` (`src/armada/alerts.py`) reads it and nothing else. Anything running as the worker account can `rm` it, and the worker then runs jobs again with no signature, no `arm-admin unlock` and no trace. Confirmed live: after the delete, `arm-admin status` said "NOT LOCKED" and the step service carried on. The one real unlock path, a signed `unlock` order (`Worker._carry_out`, `approvals.check_control`), is bypassed by the delete.

The threat is a taken-over worker account (or a job that escaped its jail and reached `<state>`). A job inside the bubblewrap jail does not see the state folder; the unshare jail did (S1, fixed on this branch).

## The smallest change: a root-owned copy that only a signed order can remove

The root helper already exists for this kind of job: it checks the administrator's signature against the root-owned `approvers` file and keeps root-owned state in `<state_root>-helper`.

1. **Engage.** When the worker trips the guard it still writes `<state>/lockdown` (so nothing else changes), and also asks the helper over its socket for `{"op": "lock", "record": ...}`. The helper accepts this from the worker's uid with no approval (locking is always safe), and writes `<state_root>-helper/lockdown` (root, 0644, created with `O_EXCL`; a second event only appends to its own `events` list).
2. **Check.** `Lockdown.locked()` returns locked if EITHER file exists. The worker can read the root file but cannot delete or edit it. Deleting its own file changes nothing.
3. **Unlock.** `Lockdown.clear()` (already reached only from `_carry_out` for a signed order, and the local `cmd_unlock`) sends `{"op": "unlock", "order": <signed control text>}` to the helper. The helper verifies the signature with `approvals.check_control` against the root-owned `approvers` file, checks `rec["lock"]` equals the `since` in the root record, then removes the root file. Only then does the worker remove its own copy. The local `arm-worker unlock` (run by the admin on the machine as root or by sudo) can remove both files directly, because root is the admin account there; as the worker account it must fail.
4. **Audit.** The helper appends each lock and unlock to a root-owned log (the S5 truncation then no longer decides whether the worker is locked).

Files touched: `helper.py` (two ops, no new socket), `alerts.py` (`engage`, `locked`, `clear`), `cli.py` (`cmd_unlock`), the helper unit's `ReadWritePaths`, tests with the fake helper in `tests/test_helper.py` and `tests/test_alerts.py`. About 150 lines.

## Why this was not built now

- It changes the helper's protocol (today it only runs signed privileged jobs) and needs the helper socket on every worker. A worker with no privileged pack has no helper installed, so installing it becomes a requirement of every install. That is an install-shape decision.
- Update path: workers with an existing lockdown file at upgrade time must be migrated (copy to the root file once, by `arm-setup update`).
- It needs a real-machine test (root-owned file, socket permissions) in a disposable machine, which is beyond a fix on fakes.

## Alternatives

| Option | For | Against |
|---|---|---|
| Root path unit copies the file when it appears | No protocol change | Asynchronous: a worker that deletes the file straight after tripping can win the race; still needs a root service per install |
| `chattr +i` on the lockdown file | One command | Needs root to set, so the same helper call; not on every filesystem |
| Re-derive lock state from the security log | No new files | The log is worker-writable and truncatable (S5); needs a root-held chain head first |
| Publish the lock to the results repository and have clients refuse | Already half there (`security.json`) | Direct has no repository; the client gate does not stop the worker running what is already queued |

## Open questions for the owner

1. Is it acceptable that every worker installs the helper (socket and unit), even with no privileged pack?
2. On unlock: signed order only, or may a local root `arm-worker unlock` also remove the root record? (Recommended: yes, root on the machine is already trusted.)
3. Should a missing worker-owned lockdown file with an existing root record be reported as "tampering" in `arm-admin status` and the security log? (Recommended: yes, one line.)
4. Should the helper also hold a root-owned chain head of the security log, closing S5 with the same mechanism?
