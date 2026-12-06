---
name: super-team
description: Execute a declarative StagePipeline of orchestration patterns with explicit human decision gates.
---

# Pattern 7 · Super team

1. Save a StagePipeline in the project's Git-backed charter. Each stage has a
   unique ID, pattern, dependency IDs, input, output, acceptance check and
   human gate. For example:

   ```yaml
   stages:
     - id: options
       pattern: council
       needs: []
       input: question.md
       output: decision.md
       accept: three positions and a recorded choice
       human_gate: captain selects an option
     - id: build
       pattern: fanout
       needs: [options]
       input: decision.md
       output: lane-heads.json
       accept: all contracted lane checks pass
       human_gate: captain approves write scopes before dispatch
     - id: verify
       pattern: builder-verifier
       needs: [build]
       input: lane-heads.json
       output: review.md
       accept: independent review and green project gates for each head
       human_gate: captain accepts the reviewed revisions
   ```

2. Verify all patterns exist, every dependency resolves, and the graph is
   acyclic before dispatch. Bind inputs to revisions and digests. Record
   each required decision against its exact stage and input before advancing
   past that gate. Expiry or silence leaves the stage waiting.
3. Run ready stages within the charter and dispatch cap. Persist stage ID,
   input digest, owner, child IDs, status and output receipt after every
   transition. A failed predecessor blocks its dependants.
4. On resume, verify receipts and check outstanding child IDs before
   retrying. Reuse completed stage outputs only for the same input digest.
   Return accepted outputs, pending human decisions and the stow commit.
