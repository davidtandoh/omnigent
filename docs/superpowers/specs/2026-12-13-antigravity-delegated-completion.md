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

Idle alone cannot distinguish an interim message from synthesis. Allow
one additional detector interval beyond the ordinary two for delayed
text. Require a committed parent answer whose native creation time is
strictly later than every direct child's terminal answer completion time.
Compare event times even if the mirrors report out of order. Keep only
the latest child time and candidate parent time, without storing text.
A new worker invalidates the previous candidate. The comparison assumes
the same native clock and proves ordering only, not semantic correctness.

If evidence is missing, ambiguous or failed at settlement, send one
failed status with an explicit failure detail. This prevents the server
from substituting a progress message. A distinct user input settles
the previous delegated turn before it opens the next one. A pending
mirror makes the previous turn incomplete. Its eventual result still
belongs to that old turn. Ignore replayed inputs.

Exercise a frozen opening step, renewed activity, two idle samples
before synthesis, missing final evidence and independent follow-ups.
The parent status still has to be observable for idle recovery.
Registration failure and messages delayed past the settling window
remain limits. Roll back the reader change to restore prior behaviour.
