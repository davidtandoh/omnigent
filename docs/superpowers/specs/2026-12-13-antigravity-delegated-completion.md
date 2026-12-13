# Antigravity delegated turn completion

An orchestrator can announce that it has launched helpers before the
helpers reply. An early idle event gives the calling session that
announcement as its result. Later answers appear only in history.

## Acceptance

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
close may take two existing detector intervals after the last mirror and the last parent update.

The server attaches persisted assistant text when it receives a terminal
status. Deferring that status preserves the existing inbox contract.
Parsing acknowledgement text would make correctness depend on wording.
Treating the invocation's done status as completion fails for asynchronous
children. Changing the inbox contract would affect unrelated harnesses.

## Amendment · Delayed text and lost children

A mirror can finish before the parent posts an interim message. Remember
delegation for the entire root turn. After the last mirror settles, require
two consecutive idle observations from the parent. New committed steps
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

A missing parent status, a failed registration or reader loss still limits
what the adapter can establish. Two idle observations cannot prove that
the native host will never send more text. Revert the reader change to
restore the previous behaviour.
