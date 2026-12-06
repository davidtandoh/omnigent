---
name: council
description: Convene Claude, GPT and Gemini in fresh contexts for a three-way decision debate.
---

# Pattern 4 · Council

1. Freeze one question, evidence packet and decision criteria. Exclude
   previous candidate conclusions. Use three fresh contexts so the first
   answers are independent.
2. Use an installed Personal Agent Kit `debate_runner.py` with its documented
   three-provider protocol, or the approved three-head Debby bundle with
   `/debate`. Check the chosen entry point and its provider readiness first.
3. Collect three independent opening positions. In each critique round,
   send each head both other positions from the previous completed round.
   Use blind labels unless the captain requests named critiques. Preserve
   original positions and revised answers with their round IDs.
4. Return agreement, strongest dissent, unresolved evidence and the decision
   for the captain. If a head fails, identify the provider and reason. Label
   the result as partial and seek a decision if the charter requires three.
