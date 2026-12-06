---
name: fanout
description: Run disjoint implementation lanes in separate Git worktrees with a conflict pre-check.
---

# Pattern 2 · Parallel lanes

1. Pin a common base SHA. For each lane, list its owner, repository, allowed
   paths, shared interfaces, generated files and expected outputs. Compare
   normalized paths, including directory prefixes. Serialize lanes that
   overlap or depend on another lane's uncommitted contract.
2. Create one branch and worktree per independent writer from the pinned
   base, for example `git worktree add -b lane-a ../lane-a <base>`. Record
   the absolute path and branch. Never reuse a dirty tree.
3. Send one exact envelope per lane via `sys_session_send` in the same
   turn, up to the desk's six-dispatch cap. Record the returned IDs.
   Wait for inbox wakes. Preserve a failed lane for diagnosis.
4. Compare each returned diff's paths with its grant. Recheck intersections
   using the actual changed files. For potentially overlapping heads, use
   `git merge-tree --write-tree <head-a> <head-b>` as a conflict pre-check.
   Sequence incompatible lanes and re-verify the adjusted head. Run
   builder-verifier on accepted changes and return their revisions.
