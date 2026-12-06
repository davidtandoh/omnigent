---
name: builder-verifier
description: Have one vendor implement a scoped change and another verify its frozen diff at the no-mistakes gate.
---

# Pattern 1 · Builder and verifier

1. Record the base commit, acceptance contract, permitted actions and exact
   gate commands. Confirm two available model vendors. Verify the actual
   model provider when the harness can route to several vendors.
2. Dispatch one builder with `purpose: implement` in its own worktree.
   Bind the result to a head revision. Save the base-to-head binary diff in
   a file accessible to the verifier. Record its SHA-256 digest.
3. Dispatch a fresh opposite-vendor verifier with `purpose: review`. Give
   it the frozen diff, its digest, both revisions and acceptance contract.
   Keep the builder's conversation and worktree out of the verifier's context.
   Require a verdict and blocking findings with file and line references.
4. Run the project's no-mistakes gate against that head within the charter.
   Select the local-only gate when publication is outside the grant. Record
   the exact commands, exit status and review receipt. A missing gate or
   independent vendor leaves the change unverified.
5. Send blocking findings back to the builder. Pin the new head, rerun the
   gate and obtain a fresh review. Return the verified revision to the
   captain for the merge decision.
