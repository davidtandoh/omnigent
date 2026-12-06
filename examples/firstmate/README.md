# Firstmate

Firstmate is a chief-of-staff desk for a captain managing several Git
projects. The desk delegates code and investigation, collects results
through Omnigent's inbox, and keeps decisions in a separate Git repository.

```text
Captain → Firstmate desk → declared workers in task worktrees
              ↑               │
              └── inbox reply ┘
              ↕
       Git-backed home        External Keel / quota-axi → admission reports → desk
```

The desk can recover project context from the home after a new chat starts.
Keel runs independently, including when Omnigent is unavailable.

## Start a desk

1. Configure the Claude SDK provider and the worker harnesses you intend to
   use. The seven worker names follow Polly. Pi is headless. Claude Code,
   Codex, Antigravity, OpenCode, Cursor and Hermes use native harnesses.
2. Choose a private Git home owned by the captain. To create a new one,
   run `git init ~/firstmate-home`. Put standing preferences in `CAPTAIN.md`
   and ideas in `EXPLORE.md`, then commit them. For a different location,
   set `FIRSTMATE_HOME` in the desk's environment. The home and project
   worktrees must be accessible on the worker host when sharing artifacts.
3. From the Omnigent checkout, run `omnigent run examples/firstmate`.
   Ask for `/bearings`, name the project and grant the required scope.
   For example, ask for a read-only comparison of two designs with no edits.
4. Ask for `/stow`. Inspect the returned commit with
   `git -C ~/firstmate-home show --stat HEAD`. For away work, approve an
   `/afk` charter and read its return envelope under `projects/<project>/`.
   The bearings skill handles these desk commands. Keep all durable
   captain and project memory here, including open items and decisions.
   Omnigent's `chat.db` holds the conversation.

## Choose a pattern

| Skill | Expected result |
| --- | --- |
| bearings | Orientation, stow commit or bounded away-work return |
| builder-verifier | Frozen diff, opposite-vendor review and no-mistakes receipt |
| fanout | Disjoint worktrees, conflict pre-check and one receipt per lane |
| best-of-n | Two or three candidates ranked against the same scorecard |
| council | Three fresh opening answers, critiques and a decision for the captain |
| specialist-review | Four review lenses and a frozen JSONL findings file |
| verbatim-envelope | A byte-exact TaskEnvelope and matching SHA-256 receipt |
| super-team | A Git-backed StagePipeline with dependencies and human gates |

## Runner policies

The desk uses Polly's blast-radius and declared-purpose policies and counts
both session sends and creates toward six dispatches per turn. Approvals
have a one-day timeout. The desk and each declared worker load the merge
and protected-scope policies because workers evaluate their own specs.

- **Merge authority.** The default `human_only` denies raw `git merge` and
  `gh pr merge`. An operator can set the merge policy's `mode: ask` on a
  particular trusted desk or worker. This requests human approval at the
  tool call. Text in a task envelope cannot grant itself merge authority.
- **Protected scope.** Gated shell and file-write tools check explicit paths,
  command operands, working directories and local Git remote URLs, including
  push URLs. They deny the bigspark organization and the station's
  `~/workspace/infra`. Direct GitHub tool writes require an identifiable
  repository. Explicit station workspace placements are checked. A remote
  SSH shell on the station has no verifiable working directory and is denied.
  Use literal paths for gated commands. Unknown write destinations, dynamic
  path expressions and unparseable shell syntax block the operation.
  Keep a shell call to one explicit directory change.
  Keep the runner and tools in the same filesystem namespace. Supply absolute
  worktree paths when handing off work.
- **Dispatch admission.** On each send or create, the runner reads the
  optional files below from its own environment. An unset variable disables
  its source. A configured source must be a regular file with an absolute
  path, at most 64 KiB and updated within five minutes. An unreadable,
  malformed or expired report blocks dispatch. The desk can still drain its
  inbox and tell the captain what needs attention.

| Runner variable | Report expected from an external publisher |
| --- | --- |
| `FIRSTMATE_KEEL_STATUS_FILE` | A local projection such as `{"status":"GREEN"}`. RED or unknown blocks dispatch. |
| `FIRSTMATE_QUOTA_FILE` | A `quota-axi --json` report with a nonempty `providers` list. Each record names its `provider` and has `state.status` equal to `fresh`. An `auth_required` record blocks all dispatch, including requests for another vendor. |

Publish snapshots atomically from outside Omnigent. Keep them read-only
to the desk and workers. The admission policy never launches Keel or
quota-axi. After a denial, restore the provider's authentication or the
governor's health, refresh the report and retry the original dispatch.

Policies inspect the tool calls a harness exposes. Native Antigravity
reports actions after execution. For that worker and Debby's Gemini head,
use a host identity with read-only inputs for reviews and no access to
protected repositories, station credentials or the governor. Use host
permissions to cover implicit destinations, shell scripts, alternate tool
surfaces and child bundles. Only dispatch a custom bundle whose guardrails
and workspace the captain has approved.
