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
close may take two existing detector intervals after the last mirror.

The server attaches persisted assistant text when it receives a terminal
status. Deferring that status preserves the existing inbox contract.
Parsing acknowledgement text would make correctness depend on wording.
Treating the invocation's done status as completion fails for asynchronous
children. Changing the inbox contract would affect unrelated harnesses.

The boundary covers registered mirrors. It cannot prove delivery after
a failed registration or reader loss. Revisit if a native completion
signal can replace mirror lifetime or a lost child strands the root.
Revert the local reader change to restore the previous behaviour.
