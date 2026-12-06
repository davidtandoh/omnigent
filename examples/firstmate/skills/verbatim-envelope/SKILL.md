---
name: verbatim-envelope
description: Pin exact TaskEnvelope bytes with SHA-256 and verify them before a child acts.
---

# Pattern 6 · Verbatim envelope

1. Save the approved TaskEnvelope as UTF-8 in the Git-backed project record.
   Include task ID, repository, base SHA, allowed paths and actions, purpose,
   acceptance checks, return destination and stop conditions. Retain the
   original bytes, including whitespace and the final newline.
2. Compute `shasum -a 256 <envelope-file>` or `sha256sum <envelope-file>`.
   Commit the file and record its digest and commit in the desk ledger.
3. Put the absolute read-only envelope path, pinned commit and expected
   digest in `args.input`. Give the recipient access to the exact bytes at
   that revision. Transport a byte-identical copy when filesystems differ.
   Keep routing metadata outside the envelope. Never paraphrase, summarize
   or reserialize its instructions in transit.
4. Before taking action, the recipient hashes the received file, compares
   the full digest and reads that verified snapshot. On mismatch or missing
   bytes, stop and return the expected and observed digest. On success, bind
   the return receipt to task ID, digest, revision and evidence. Any change
   to the contract requires a newly approved envelope and digest.
