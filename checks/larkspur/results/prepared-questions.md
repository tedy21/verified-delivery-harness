# Prepared questions: offline test, 18 December 2026

No model was called. This is a replay of recorded answers, not live discovery. The questions were written with those answers known, so it shows that the steps work, not that new answers will come.

- 19 topics, 31 questions asked: 7 confirmed, 3 uncertain, 9 unanswered, 0 conflicting.
- Confirmed: cutoffs, allergen swaps, missing items, spoiled items, EUR 300 approval, office approval, duplicate tickets. These were all known from the first run. Nothing new was found.
- Uncertain: cancel, pause and address cutoffs. Declan said "a change after the cutoff applies to the following week" without naming them.
- Requirement 7 is unknown.
- The second wording for the EUR 300 approval got no answer on the replay; the first did.
- Ten answers written in other words: 8 recognised, 2 shown as "must be read by a person", none lost.
- Halden, whose answers were not used to write the judging code: 4 of 4 stated rules confirmed; a rule credited to the wrong owner stayed uncertain.

Run again: `python -m vdh.pipeline.prepared checks/larkspur/questions.json conversations/larkspur-pantry-ed7e6979/larkspur-order-1.jsonl`. Tests: `tests/unit/test_prepared_interview.py`. Used live with `VDH_PREPARED_QUESTIONS=checks/larkspur/questions.json`, which is not set.


Later on 18 December four topics for Tomás were added (23 topics, at most 46 questions). Replayed on the recorded people: 39 asked, 7 confirmed, 3 uncertain, 13 unanswered. The four new ones got no answer on replay, as expected: nobody asked him these in the first run.
