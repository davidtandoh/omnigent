---
name: best-of-n
description: Compare two or three isolated implementations on a deterministic scorecard pinned before dispatch.
---

# Pattern 3 · Best of N

1. Choose N = 2 or 3 within the charter budget. Pin the same base, input
   fixtures, tool versions, test commands and evaluation environment. Commit
   the scorecard in the project home record before seeing any candidate.
2. Specify mandatory acceptance checks and an integer score for each
   additional check, such as one point per passing fixture. Define a tie
   rule in advance, such as fewer changed files then candidate ID. A failed
   mandatory check disqualifies the candidate regardless of points.
3. Create N separate worktrees and fresh worker sessions. Send the identical
   contract and fixtures with only the destination and candidate ID changed.
   Keep candidates independent. No publication is needed to score a diff.
4. Evaluate every returned head with the same commands and inputs. Record
   head, exit codes, points and tie rule in a table. Mark missing evidence
   ineligible. If all fail, return the failures to the captain.
5. Send the winner and its original contract to builder-verifier. Preserve
   the alternatives and scorecard until the captain accepts the outcome.
