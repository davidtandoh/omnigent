# Session custody and maintenance

API maintenance must keep a live native turn and its tools available. The
runner is the session owner. The host daemon and the API server are replaceable
attachments.

```text
Phone / Firstmate → API server ↔ host attachment
                                  │ exclusive attachment claim
                                  ▼
                        stable session runner
                          ├─ native agent process and app-server
                          ├─ private tmux terminals and helpers
                          └─ MCP tool relay and policy callbacks
```

Replacing the API server preserves the host, the runner and the native
process. Replacing the host preserves only sessions that the host has admitted
to durable custody.

## Current scope

No harness is admitted to durable custody yet. `SUPPORTED_HARNESSES` is empty,
and the [launch receipt](runtime-launch-contract.md) reports
`durable_custody=false` for every harness. The custody library, its receipts and
its exact-end procedure are present and unit-tested, but the host does not
install custody for any session until a harness passes a real native survival
proof on the owner-keyed custody record. Admission therefore changes only when
that proof lands, not through configuration.

What works today for every harness:

- API maintenance stop and start with the host, runners and native processes
  retained.
- Host retention of its runners beyond the loopback refusal horizon during an
  API outage.
- Truthful terminal teardown: failed termination produces a named refusal,
  never a successful ending or deletion event.

Terminal cleanup closes the terminal before releasing its environment, skills,
native bridge files or app-server. Exit finalization propagates failure before
publishing `TerminalExitEvent`. Session cleanup and terminal DELETE propagate
named JSON refusals. If the runner explicitly refuses session deletion, the API
preserves the conversation and server-owned files. An offline or unbound runner
still permits server-side deletion. Shutdown attempts each independent terminal
and releases that session's dependencies only after its terminal cleanup succeeds.
A shutdown refusal reaches the session's forwarder through its existing
cancellation path before the event loop exits. Both Codex forwarder cleanup paths preserve the
app-server and routers when cancellation carries that named refusal. After a
Codex rotation, shutdown matches terminals to their app-server using the
runner-generated `--remote` URL. An explicit `CODEX_HOME` override does not
change this association. It closes that app-server only after registry
cleanup succeeds for every matching terminal. Session deletion and reset check
registered dependents by remote app-server URL. A stale bridge label cannot
prove that a transferred terminal ended. A successful auxiliary exit keeps the
app-server turn running and permits TUI recreation; later deletion or reset can
close its dependencies when no registered dependent remains.

An actual terminal cleanup refusal is latched on its existing Codex app-server
object before terminal registration is removed. The first named refusal remains
for that app-server object's lifetime. Later cleanup, shutdown, and replacement
preserve its dependencies and return the refusal. A different terminal's
successful exit does not clear it. Shared-resource disposal checks this guard
after terminal cleanup and before closing the primary environment or deleting
skills. Bridge deletion checks every targeted directory against the same owner
guard. The refusal retains the failed session ID, so a lost transfer response
or a failed label lookup cannot hide the successor from its owner. Terminal
recreation uses the same guard before preparing a bridge or replacing a relay.
A registered dependent or latched refusal blocks recreation across rotation.
This fails closed after a true failure; it provides no recovery or eventual-clearance
guarantee and creates no serialized state or terminal ownership claim.
OpenCode also preserves its server when cancellation carries a refusal.
A helper terminal left in the launch session cannot authorize cleanup of the
rotated terminal's dependencies. Nested cleanup and repeated cancellation retain
the named refusal. Successful terminal shutdown still closes the associated
native dependencies.

A kill-failed live terminal becomes unregistered without claimed ownership.
Its private directory and dependent resources remain intact on refusal. This
slice does not track that terminal for subsequent cleanup, guarantee eventual
cleanup, or prove durable custody. Failed launches have no separate retained
terminal state or reaper exclusion. The owner-local cleanup refusal is the only
new error condition; it is not custody. Real custody remains later work.

Close, launch and transfer retain the existing per-instance exclusion. Transfer
acquires both source and destination locks; contention refuses with `owner_busy`.
Watcher exit callbacks run after releasing the instance lock. If native Codex
rotation refuses, forwarding stops with `native_rotation_refused` in the existing
bridge error record. It does not consume later events against the old thread or
claim transfer success. There is no rotation retry in this slice.

The [binding commands](#firstmate-launch-binding-and-reattachment) are not yet
available for live sessions. `runtime session-contract` and `runtime end-session`
refuse `unavailable_probe` when the custody directory is absent, or
`record_mismatch` when that directory exists but its record is missing or invalid.

## Ownership and adoption

Before starting native resources, an admitted runner acquires the private
session's `owner.lock`. The runner records a new owner generation and its exact
process identity. The owner watchdog checks the session lease across threads.
Loss of the launch parent does not end a valid lease. Loss of the lease still
requests shutdown. Existing orphan sweeps and resource cleanup remain active.

A host acquires `attachment.lock` before adopting a session. Adoption verifies
the host ID, endpoint, config identity, held owner lease, exact process start
times, helper processes, socket identities and retained bridge config digests.
The host never launches another native agent for a live session. Repeated
adoption by the same attachment is idempotent. Concurrent adoption refuses
`owner_busy`. A replacement increments the attachment epoch once.

Before relaunching a bound Codex runner, the API asks the authenticated host for
that exact runner's status. The host adopts verified retained owners before
answering. A live owner keeps its existing binding while its tunnel reconnects.
If the host connection changes or gives no valid status, the API refuses
relaunch without changing the binding.

A custody record is keyed by the session ID that launched the owner. A native
conversation rotation (`/new`, `/clear`, `/fork`) moves the main terminal
resource to the successor session in the runner's registry only. The custody
record does not follow that rotation; the owner-keyed record that tracks the
active conversation as a label is the next change. A custody-owned helper
terminal cannot leave its owner's session scope: a transfer to another session
refuses `scope_mismatch`.

The retained runner owns its inference config, MCP relay, policy callbacks,
native app-server and terminals. Host replacement does not rebuild them.
Replacement of the owner and owner-crash survival are outside this contract.
A runner restart uses relaunch-and-resume; it does not preserve the same live
turn. An operating-system reboot also requires recovery.

## Read the session receipt

Use the selected runtime executable and existing approved data/config paths:

```sh
/absolute/runtime/bin/omnigent runtime session-contract \
  --session conv_example --json
```

The command is read-only. Success prints one canonical JSON object and exits
zero. Refusal exits one with `schema_version=1` and `error.category`. A live
receipt verifies the owner lease and resources. An ended receipt is a retained
tombstone and does not claim resource liveness.

| Field | Type and meaning |
| --- | --- |
| `schema_version` | Integer `1`. Reject other schemas. |
| `session_id`, `runner_id` | Exact durable session ID and token-bound runner ID. |
| `harness` | String `codex-native`. The record schema admits this value only; other harnesses arrive with their own survival proof. |
| `host_id`, `endpoint`, `workspace` | Exact host scope, server URL and launch workspace. |
| `owner_generation` | Opaque generation string. Required when ending a session. |
| `owner` | Process identity: integer `pid`, numeric `started_at` in Unix seconds, string `pid_ns`, string or null `boot_id`. Start identity and local user ownership reject PID reuse. macOS uses `pid_ns=none` and null boot ID; the live kernel lease remains required. |
| `owner_runtime_generation` | Measured `sha256:` runtime generation of the retained runner. A replacement attachment may have another generation; the receipt does not relabel the owner. |
| `config_digest` | SHA-256 hex digest of the global config path/bytes and the `OMNIGENT_CONFIG_HOME`, `OMNIGENT_DATA_DIR`, `CODEX_HOME` and `OMNIGENT_CODEX_PATH` selectors. The launch receipt lists each selector as an allowed client input. |
| `environment_digest` | SHA-256 hex digest of canonical validated explicit native environment values. Values are not persisted here. |
| `config_files` | Array of `{path: string, digest: string}` for retained inference config. Digests use SHA-256. |
| `state` | String `starting`, `live` or `ended`. `live` follows terminal publication; it is not a claim that a turn is active. |
| `terminals` | Array of terminal receipts defined by `TerminalReceipt` in [custody.py](../omnigent/runner/custody.py). A pending reservation has null socket identity and process fields; publication fills these fields before the terminal can be used. |
| `helpers` | Object keyed by helper name. `codex_app_server` identifies the actual native process, with exact PID/start identity. |
| `resources` | Object keyed by resource name. Values are `{path, digest}` for retained tool/policy bridge config. |
| `reattachment` | Null or `{schema_version: 1, generation: string, process: process identity, epoch: integer, state: attached or detached, owner_generation: string}`. This records the last attachment claim; it does not independently assert host liveness. |

State lives at `<data>/custody/<sha256(session_id)>/`. The custody directories
are owned by the local user with mode 0700. Receipts use private atomic writes
and bounded regular-file reads. Refusal does not remove records or signal
foreign processes. Ended tombstones remain available for diagnosis.

## Firstmate launch binding and reattachment

The public Codex binding commands exist and keep their schema:

```sh
omnigent codex --server URL --binding-json > session-binding.json
omnigent codex --reattach-binding session-binding.json --binding-json
omnigent codex --reattach-binding session-binding.json
```

The binding is a projection of the custody receipt: schema version `1` with
`session_id`, `runner_id`, `harness`, `owner_generation`, `host_id`,
`endpoint`, `workspace`, `config_digest`, `environment_digest`, `owner`,
`native` and `terminal`. Unknown fields or schema versions refuse. While no
harness is admitted, `--binding-json` and reattachment with a valid binding
refuse `unsupported_custody`. An unreadable or invalid binding file instead
refuses `record_mismatch`. A consumer that already follows this
schema needs no change; the owner-keyed record will add the active conversation
alongside the launch session under a new schema version.

## Maintenance and intentional end

Run these commands only within the existing configured endpoint and ownership
scope. They preserve the configured data paths and routes.

| Operation | Command and effect |
| --- | --- |
| API maintenance stop | `omnigent server maintenance-stop --json` verifies the exact API process, port owner and auth/config signature; then stops only that API process. Returns `schema_version=1`, `endpoint`, `state=detached`. |
| API maintenance start | `omnigent server maintenance-start --json` restores the recorded fixed port, base path and auth/config. A live previous API, occupied port or config drift refuses. Returns `schema_version=1`, `endpoint`, `state=ready`. |
| Host maintenance detach | `omnigent host maintenance-detach --server URL` detaches the exact selected host. Admitted session owners are preserved; runners without custody are terminated, as on `host stop`. Start `omnigent host --server URL --no-open --non-interactive` to reattach. |
| End one session | `omnigent runtime end-session --session ID --owner-generation GENERATION --host-id HOST --server URL --json` verifies the exact scope and resources, signals only that owner, waits for intentional resource cleanup and retains the tombstone. Returns `schema_version=1`, `session_id`, `owner_generation`, `state=ended`. Repeating the same exact end is idempotent. |

API maintenance currently qualifies only header authentication, absolute local
SQLite database and artifact paths, and an optional regular config file. The
schema-2 maintenance receipt records these effective paths, the working
directory, the exact single-user marker and configuration/environment digests.
It never records secrets or raw launch arguments. The restart uses this bounded
recipe and checks the new API process's receipt after readiness. A managed
child publishes only this maintenance receipt. The parent publishes discovery
after verifying readiness and port ownership. A failed start terminates and
reaps only the owned child. Package version remains part of normal runtime
reuse detection but is absent from maintenance configuration identity. The
internal `OMNIGENT_HOST_DAEMON_CONFIG_SIG` launch marker and injected
`OMNIGENT_LOG_TTY_FD` descriptor are also excluded. Logging preferences remain
part of configuration identity.

Non-header authentication, nonlocal databases, relative artifact paths and a
separate conversation database, execution-timeout or agent CLI overrides
refuse `unsupported_restart` before shutdown. Old unqualified receipts also
refuse. Config-file or environment drift refuses before stop or start. Restore
the approved inputs before retrying; no generic launch replay is supported.

Normal `host stop` and combined `server stop` retain intentional session
teardown. `server stop` and global `stop` end each custody record separately
and report refusals by category; the daemon stays up while any custody remains
unresolved. The maintenance commands provide the distinct detach operation.
They do not change credentials or grant native tool permissions.

### Exact end

Exact end holds the session's `operation.lock` for the whole operation. It
requires the exact session ID, owner generation, host ID and endpoint. It does
not compare the caller's current config digest. Unrelated global config bytes or
a changed `CODEX_HOME` or `OMNIGENT_CODEX_PATH` therefore do not block the end
of an already authorized owner. Adoption and strict reattachment still refuse
`config_mismatch`.

1. If the owner lease is held, end verifies the owner and every recorded
   resource. Then it sends SIGTERM to that owner only. The wait is bounded by the
   owner's recorded cleanup budget, calculated by `owner_stop_grace_s` in
   [custody.py](../omnigent/runner/custody.py). Success requires the same owner
   generation's `ended` tombstone after the owner exits.
2. If the owner lease is free, end acquires that lease. It then proves that the
   owner, each helper and each terminal tmux/pane process are absent. Each
   terminal socket path and each policy resource path must also be absent.
3. For a released owner, end rereads the receipt under both locks. If the
   receipt still matches the proven receipt, end writes the `ended` tombstone.

A released-owner proof refuses a live, reused or unknown process identity,
a held or unknown lease, retained resources, a foreign socket inode or a changed
receipt. A foreign scope refuses in either path. Failed verification does not
authorize signaling or deleting resources. After SIGTERM, a timeout or missing
`ended` tombstone returns `process_pending`; the owner may already have performed
some cleanup. The caller does not force-kill the owner or delete remaining
resources on this refusal.
A concurrent end refuses `owner_busy`; a repeated end returns the same result.
A dead PID or a free lease alone is not sufficient evidence.

The host uses the same owner cleanup budget when it stops a retained owner.
When the host detaches, it releases each attachment claim independently. A
malformed or foreign attachment receipt stays unchanged and is logged by
category only. The host then continues with the remaining claims.

An already connected loopback host retries API connection refusal beyond the
old 100-attempt horizon, with bounded backoff. An unproven endpoint still has
the original refusal limit. HTTP 401/403 remain explicit authentication denial;
the launch receipt reports `auth_denied`. A network outage is not authorization
to discard or replace credentials.

## Stop a disconnected session's owner

A session can lose its runner connection while its native process still runs.
The session snapshot cannot prove that the native process ended. This operation
gives a caller that proof, or a named refusal.

```text
Caller → POST /v1/sessions/{id}/stop-owner → API server
                                               │ host.stop_session_owner
                                               ▼
                                   host that launched the runner
                                     ├─ owner record (runner-owners/)
                                     ├─ exact runner process
                                     ├─ tmux servers the runner claimed
                                     └─ pane process trees of those servers
```

The host that launched the runner is the only authority. The API server only
routes the request and stores the result.

### Owner record

When a host launches a runner for a session, the host writes one owner record
under `<data>/runner-owners/`. The record holds:

- the session ID, runner ID, host ID and server endpoint;
- the harness;
- the runner process identity: PID, start time, PID namespace and boot ID;
- a start stamp that a stepped wall clock does not change, where the platform
  offers one;
- the snapshotted owned processes (PID and start stamp) that are not yet
  proven gone, and the names of the terminals whose pane trees were
  snapshotted. The owner stop and the orphan sweep write these entries.

The host and a runner start can both run the orphan sweep, so more than one
process writes the record. Every write holds the record's file lock
(`<record>.lock`).

The record survives a host restart. A session launched by a host build that
does not write this record has no record, and the operation refuses.

### What the host stops or proves absent

The receipt covers three things:

1. The runner process that the record names.
2. Every terminal tmux server whose owner claim names that runner process.
   Each terminal directory already carries this claim (`owner.pid`); the
   orphan sweep uses the same claim.
3. Each pane process of those servers, and all of its descendants. The host
   snapshots them by PID and start stamp before it stops anything. A process
   that later holds a snapshotted PID with another start stamp is not owned.

### Orphan sweep first

When a runner dies, the host's orphan sweep can reap its terminals before any
stop request. The sweep keeps its policy: it kills only the tmux server of a
terminal whose owner is proven dead. When exactly one unended owner record
names that owner's PID, PID namespace and boot, the sweep also does this:

1. It takes the record's lock. If the lock is busy, it keeps the terminal for a
   later sweep.
2. It snapshots the terminal's pane process trees and adds them, with the
   terminal name, to the record. If tmux cannot list the panes, it keeps the
   terminal for a later sweep.
3. It kills the tmux server and removes the terminal directory.
4. It drops the snapshotted processes that are proven gone from the record.

A later stop verifies the processes that remain. A terminal whose claim
matches no record, or more than one record, is reaped as before.

This is the owner contract of the wrappers whose native agent runs only inside
a runner-owned terminal: `claude-native`, `kiro-native` and
`antigravity-native`.

### Codex: the app-server process group

A Codex session is owned by its app-server, not by a terminal. The app-server
leads its own process group, so a runner that dies leaves it running. Codex
already registers each app-server in its process registry for crash cleanup.
At that same point the runner records the app-server in its owner record: the
group leader's PID and start stamp.

For `codex-native` the receipt covers:

1. The runner process.
2. Every recorded app-server process group. While the recorded leader runs,
   each process in its group is owned, snapshotted, stopped and verified.
3. Each terminal the runner still claims, such as the Codex TUI, with its pane
   process tree. The TUI is a replaceable view of the app-server. A TUI that
   the runner closed earlier is not part of the receipt.

The kernel reuses a PID only when no process uses it as a group id. If another
process now holds the recorded leader's PID, the recorded group is gone, and
the host signals nothing in it. If the leader has exited but processes remain
in its group, the host cannot tell them from a later group with the same id.
It reports them as `incomplete` and does not signal them.

A Codex session whose runner closed its app-server and exited is proven
`already_absent` from the recorded group. A Codex runner with no recorded
app-server and no claimed terminal is `unproven`.

OpenCode also keeps a server outside any terminal, but that server does not
lead its own process group and has no registry entry. The operation refuses
`opencode-native`, and every harness not named here, with
`unsupported_harness`.

A host without POSIX process groups, such as a Windows host, cannot verify an
app-server group. The runner records no group there, and the host refuses
`codex-native` with `unsupported_harness` before it signals anything.

### Procedure

1. The API server refuses `ownership_unknown` when the session has no host and
   runner binding of its own. A sub-agent on its parent's runner has none.
2. The API server refuses `runner_connected` while the runner connection is
   live. Stop a live session with the `stop_session` event. A `codex-native`
   session is the exception. The API server asks the connected runner for the
   session's open terminals. If the runner lists one, such as a Codex TUI, the
   API server refuses `native_view_attached`. If the runner cannot answer, the
   API server refuses `runner_connected`. If the runner lists none, the API
   server sends the runner the `stop_session` event and marks the runner's
   sessions as intentionally stopped, so the disconnect is not reported as a
   crash. It then continues with step 3. The host stops the live runner in
   step 5, so the receipt is `stopped`.
3. The host reads the owner record for the exact runner ID. A missing or
   invalid record refuses `ownership_unknown`. A record for another session,
   host or endpoint refuses `scope_mismatch`.
4. The host takes the record's lock; if an orphan sweep holds it for 30
   seconds, the host refuses `owner_busy`. The host snapshots the pane
   process trees of the claimed tmux servers. It adds the snapshot to the
   entries that the orphan sweep or an earlier incomplete stop kept, and
   writes them into the owner record. If tmux cannot list the panes of a
   server that is still there, the host refuses `process_pending` and
   signals nothing.
5. If the recorded runner process is live, the host stops it. A runner that
   the host still tracks goes through the same stop as `host.stop_runner`,
   including the custody check and recorded grace of a durable owner. Other
   runners get SIGTERM, a bounded wait, then SIGKILL. If the process is still
   live, the host refuses `process_pending`.
6. The host ends each terminal tmux server that the runner claimed. If a
   server cannot be ended, the host refuses `process_pending`. Servers ended
   before it stay ended.
7. The host sends SIGTERM, then SIGKILL, to each snapshotted process that is
   still running with its snapshotted start stamp. If one still runs, the
   host keeps it in the owner record and returns `incomplete` with its PID.
8. If the record names no terminal of the runner, the host returns
   `unproven`. Nothing shows what happened to the runner's pane processes.
9. The host writes the receipt into the owner record and returns it.

The result is `stopped` when step 5, 6 or 7 ended a live process. The result
is `already_absent` when nothing was live. An `incomplete` or `unproven`
result is not a receipt: the API server does not record an ended state for
it.

Which terminal endings can reach a receipt:

| How the terminal ended | Result |
|---|---|
| The terminal is still there when the stop runs | `stopped` or `already_absent` |
| The orphan sweep reaped it for a recorded runner | `already_absent`, or `incomplete` while a snapshotted process runs |
| The runner closed it: the native CLI exited, a session stop, or a runner shutdown | `unproven` |
| A host build without the sweep record reaped it | `unproven` |

The runner does not record a terminal that it closes itself. If the record
names another terminal of the same runner, a terminal that the runner closed
earlier is not part of the receipt. A repeated
request returns the stored receipt and signals nothing.

Only a missing process, or an exited process not yet reaped, proves the runner
gone. If a live process holds the recorded PID with another start stamp, the
PID was reused or the clock moved. The host cannot tell these apart, so it
refuses `record_mismatch` and signals nothing. A record from another PID
namespace or boot refuses `unavailable_probe`.

A refusal before step 5 signals nothing. A `process_pending` or
`unavailable_probe` refusal at step 5 or later can follow a partial stop: the
host may already have signalled the runner or ended some terminals. Retry
it. The owner record keeps the snapshot, so a retry checks every owned
process again.

The operation signals only the recorded runner and the snapshotted pane
process trees of terminals that runner claimed. It does not search for
processes by name, and it does not restart the host or the API server.

See [Stop Session Owner](../omnigent/server/API.md#stop-session-owner) for the
request and the response fields.

## Refusal categories

Custody commands use `owner_busy`, `scope_mismatch`, `config_mismatch`,
`record_mismatch`, `foreign_socket`, `stale_attachment`, `process_pending` and
`unavailable_probe`. Internal creation can also refuse `unsupported_custody`.
Host relaunch adds `binding_mismatch` and `harness_mismatch`. API maintenance
uses `record_mismatch`, `config_mismatch`, `occupied_port`, `process_pending`
and `unavailable_probe`, plus `unsupported_restart` for unqualified launch
recipes. A session owner stop uses `ownership_unknown`, `scope_mismatch`,
`runner_connected`, `native_view_attached`, `host_unavailable`, `unsupported_harness`,
`record_mismatch`, `unavailable_probe`, `process_pending` and `owner_busy`. Errors do not include raw process output or environment values.
Refusals do not authorize further destructive cleanup. See
[exact end](#exact-end) for refusals after an authorized SIGTERM.

## Evidence and next steps

`tests/host/test_runner_owner.py`, `tests/host/test_stop_session_owner.py` and
`tests/server/integration/test_session_owner_stop.py` cover the session owner
stop with real child processes as runners and a fake host.

Unit and integration suites cover the custody records, locks, receipts, exact
end, launch receipt, API maintenance and host retention:
`tests/runner/test_session_custody.py`, `tests/runner/test_session_custody_end.py`,
`tests/runner/test_session_binding.py`, `tests/terminals/test_registry_custody.py`,
`tests/host/test_launch_contract.py`, `tests/host/test_server_maintenance.py`,
`tests/host/test_connect.py` and `tests/e2e/test_local_server_lifecycle_e2e.py`.

`tests/e2e/test_session_custody_e2e.py` drives real Codex and tmux through host
death, adoption and API outages. It is skipped while no harness is admitted and
returns with the owner-keyed custody record.

Planned in order, each as its own change: the owner-keyed custody record with
active and retired session labels and a pending-rotation field; Claude
rotation retry from its durable hook record plus a real Claude survival test,
which admits `claude-native`; Codex rotation publication from the pending
record within the native delivery and finite-buffer limits, which re-admits
`codex-native`; then the binding schema that reports the active conversation.
