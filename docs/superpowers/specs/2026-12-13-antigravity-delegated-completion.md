# Antigravity delegated turn completion

An orchestrator can announce that it has launched helpers before the
helpers reply. An early idle event gives the calling session that
announcement as its result. Later answers appear only in history.

## Acceptance · Criterion 2 remains open

1. Mirror the user's request, two native children, a launch announcement,
   an interim reply and a final answer. Keep the announcement and interim
   reply visible. While either child is still being mirrored, neither
   assistant text nor a quiet parent can settle the root turn.
2. Emit the terminal event once, after the answer has been posted. If
   the answer arrived before the mirrors settled, use the existing
   consecutive idle observations to close without another text event.
   Replayed steps cannot repeat the terminal event.
3. Keep terminal errors immediate. Preserve ordinary tool turns and the
   lifecycle of nested mirrors, including cancellation on teardown.
4. Verify the event ordering with synthetic trajectories in the existing
   reader tests. A live parent inbox check requires a separate rollout.

## Architecture decision record · Gate root completion on active mirrors

Use the same turn boundary for the poll and stream readers. Track only
the root's outstanding direct mirrors. The registration map also holds
completed tasks for replay deduplication, so its size cannot indicate
live work. Use one transient reference per active task and constant
time for a completion check. Add no poll, timer or request. A delayed
close uses the existing detector after the last mirror and parent update.

The server attaches persisted assistant text when it receives a terminal
status. Deferring that status preserves the existing inbox contract.
Parsing acknowledgement text would make correctness depend on wording.
Treating the invocation's done status as completion fails for asynchronous
children. Changing the inbox contract would affect unrelated harnesses.

## Amendment · Delayed text and lost children

A mirror can finish before the parent posts an interim message. Remember
delegation for the entire root turn. After the last mirror settles, require
three consecutive idle observations from the parent. New committed steps
restart that count. Keep the ordinary text close for independent turns.
An explicit planner error still closes immediately.

Use the existing 60-poll quiet window as the limit for consecutive child
reads that fail, return no steps or never open a turn. A readable open
turn resets that count. A long build with a readable transcript retains
the existing idle checks and backoff. The limit counts completed polls,
not elapsed seconds. No new timer or network request is required.

If a mirror is lost, fail the child and report the delegated turn as
failed when the parent settles. Do not report progress as a successful
result. An old mirror cannot change a later turn. Exercise empty reads,
repeated errors, recovery, late interim text, replay and a fresh turn in
the synthetic reader tests.

## Amendment · Frozen transcripts and turn ownership

A readable opening step can repeat forever. At each existing quiet check,
distinguish an explicit running status from missing, malformed or failed
status reads. Keep the backoff for running work. Fail a direct mirror
after two consecutive unknown checks without progress. Reset the count
on new committed steps or a confirmed running status.

If a mirror fails, include explicit failure detail so the server cannot
substitute progress for the error. A distinct user input settles
the previous delegated turn before it opens the next one. A pending
mirror makes the previous turn incomplete. Its eventual result still
belongs to that old turn. Ignore replayed inputs.

Exercise a frozen opening step, renewed activity, two idle samples
before synthesis, delayed progress and independent follow-ups.
The parent status still has to be observable for idle recovery.
Registration failure and messages delayed past the settling window
remain limits. Roll back the reader change to restore prior behaviour.

## Third-round reassessment · High review tier · HOLD

Accepted the delayed-progress counterexample against 2a349dc. The reviewed
spec, reader and tests match that revision byte for byte. Two rounds
improved liveness and turn ownership. Finality remains unresolved because
a progress update can start after the workers finish and then go quiet.
Neither event ordering nor silence identifies the author's final answer.

Require native protocol evidence and paired synthetic cases that differ
only in authoritative finality evidence. Check both poll and stream paths
and the server's terminal handling. Preserve ordinary successful replies.
Separate liveness and ownership from any unsupported finality guarantee.
Require independent review of the resulting revision before merge.

### Protocol evidence and scope of the repair

Static inspection of the installed agy protobuf descriptors (binary
SHA-256 `7cd27f5a70f4ac8987f71f63bd46cea9be4eb02eb7782495dce665c7b37adc11`)
and the repository fixtures found no verified binding between a final
parent answer and a terminal turn.

- Both poll and stream fixtures have DONE planner text with
  `STOP_REASON_STOP_PATTERN`. Their tool dispatch fixtures share that
  stop reason. `Step.plannerResponse` (20) has no final-answer flag.
  `Step.finish` (12) has separate output fields. No checked-in trajectory
  establishes it follows a delegated planner answer or identifies one.
- `AgentStateUpdate.fullyIdle` (18) describes activity.
  `CascadeTrajectorySummary.latestExecutorTerminationReason` (28)
  describes an executor. `ExecutorMetadata` has an execution ID, last
  step index and auto-continue information. An executor can stop without
  ending the user turn. `TurnSummary.responsePreview` (3) carries no
  terminal verdict. The computer viewer's subagent outcome is scoped
  to a different service.
- The reader consumes step lists and cascade status. On idle, the server
  can attach the latest persisted assistant text in
  `server/routes/_sessions/orchestration.py`. It may be progress.

Withdraw the timestamp test for success or failure. Preserve the existing
three samples and emit a diagnostic that delegated idle leaves finality
unverified. Missing or equal times alone must never fail valid work.
Retain explicit failures for lost mirrors, child errors and superseded
pending work. Treat native BUSY as activity alongside RUNNING.

The synthetic negative and positive both start at 23:57:39 UTC after
the last worker at 23:57:38. Check the committed text in each case and
show the same unverified idle boundary. These characterize the gap.
Keep merge on hold until a paired native trace or documented contract
binds a specific parent answer to turn completion in both reader paths.
