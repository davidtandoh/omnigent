---
name: specialist-review
description: Collect independent Security, Performance, Architecture and UI findings against a pinned revision.
---

# Pattern 5 · Specialist review

1. Pin the base, head and diff digest. Give four fresh, read-only reviewers
   the same artifact and contract with one lens each. Security checks trust
   and authorization boundaries. Performance checks work and memory at the
   stated load. Architecture checks ownership and dependencies. UI checks
   interaction, accessibility and recovery.
2. Dispatch the four reviews in parallel with `purpose: review`. Require a
   severity, concrete location, observable impact and supporting evidence.
   A lens with no findings returns its reviewed scope. A missing lens stays
   marked incomplete.
3. Collect the board before editing. The desk freezes the findings into
   `.keel/evals/frozen-findings.jsonl` in the authorized project evidence
   workspace. Write one JSON object per finding with `id`, `lens`, `head`,
   `diff_sha256`, `severity`, `location`, `impact` and `evidence`. Preserve
   dissent and record coverage, including empty lenses, in the return record.
4. Validate each line as JSON and record the file digest in the Git-backed
   home. Preserve any previous board before creating a new one. Give the
   captain the findings and digest. Keel can consume the evidence externally.
