---
name: bearings
description: Orient the captain, stow a Git checkpoint or resume an away charter from the Firstmate home.
---

# Bearings

1. Resolve the home from `FIRSTMATE_HOME` or `~/firstmate-home`. Verify it
   is the root of a Git working tree. If absent, ask the captain to select
   or initialize the home. Never initialize a project checkout in its place.
2. For `/bearings`, read `CAPTAIN.md`, `EXPLORE.md` and the active
   `projects/<project>/STATUS.md`. Read the last stow and outstanding
   charters. Compare recorded revisions with project Git state. Return the
   current objective, last verified result, next decision and open work.
3. For `/stow`, update the project status with the task, revision, evidence,
   outstanding session IDs and next action. Stage only the intended home
   files, inspect the staged diff and commit the checkpoint. If other
   changes are staged, use a path-limited commit. Report the home commit ID.
   If Git fails, surface the pending checkpoint before claiming persistence.
4. Before `/afk`, obtain the captain's charter. Save the objective, repository,
   base revision, permitted actions and paths, deadline, budget, human gates
   and stop conditions in `projects/<project>/charters/<id>.md`. Commit it
   before dispatch. A timer can wake the desk at the deadline. A timeout
   never grants a pending approval.
5. On return, read that committed charter and collect the children's inbox
   receipts. Save `projects/<project>/returns/<id>.md` with charter commit,
   completed and blocked steps, verified revisions, gate results, spend if
   known, remaining work and decisions. Stow it and give the captain the
   return path and commit ID. Put newly discovered ideas in `EXPLORE.md`
   for triage. Exclude secrets and raw transcripts from home records.
