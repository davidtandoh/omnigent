---
name: debate
description: Run parallel Claude, GPT and Gemini answers and blind or labeled cross-critique rounds before synthesis.
---

# Debate

1. Agree on the question, supplied references and round count. Run one critique
   round by default. Use blind critiques by default. Use labeled critiques
   when the user requests attribution during the debate.
2. For round 0, send the same ANSWER message to `claude`, `gpt` and `gemini`
   in parallel. Use a fresh title per head for this question. Keep each handle.
   Reuse independent opening answers already collected for this question.
3. Wait for each active head to return or fail. Use inbox wakes. Freeze the
   complete round's answers before sending any critique. Keep the author map
   private. In blind mode, replace author headings and identifying signatures
   with neutral labels. Preserve the substance. In labeled mode, retain names.
4. For each requested round, send one CRITIQUE to each active head in the
   same turn. Continue its own thread. Include the question and **all other
   active heads'** frozen answers from the preceding round. For three heads
   there are three parallel calls and six peer assessments. Ask each critic
   for one assessment per peer and its own revised answer. Never feed an
   early reply from the current round into another critique in that round.
5. If a head fails, disclose the head, round and observed reason. Keep any
   completed earlier answers labeled with their round. Continue with the
   remaining pair. If fewer than two remain, stop critiques and report the
   available evidence. With no answers, report the failure.
6. Reveal attribution in the final report. Show each head's last completed
   position, what changed, shared conclusions and remaining disagreements.
   Cite the specific peer argument that moved a position when available.
