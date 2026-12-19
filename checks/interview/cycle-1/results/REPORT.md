# Result of the offline interview test, 18 December 2026: FAILED, stopped after the first run

Design and criteria: `docs/INTERVIEW_TEST.md`. Frozen files unchanged. Full record: `larkspur-1.json`.

| Call | Tokens in | Tokens out | Cost (USD) |
|---|---|---|---|
| Questions, round 1 | 3667 | 1892 | 0.0013127 |
| Questions, round 2 (cut off at 2500) | 6455 | 2500 | 0.0018955 |
| Findings | 3074 | 4518 | 0.0025664 |
| Total | 13196 | 8910 | 0.0057746 |

Found: cutoffs, missing items, spoiled items, office approval, merging duplicates. Missed: allergen swaps, the EUR 300 approval limit. Unsupported claims: none of 10.

Causes
1. The second round of questions was cut off at the token limit. The harness read that as "no more questions", so nothing was asked twice and the interview ended at 24 of 45 questions. Defect in the harness.
2. The replay gave Declan's words to two questions for Aoife, one of them about the approval limit, because a recorded question without an answer was filled with another person's text. Defect in the test. Without it that question would still have missed: the replay would have repeated the refund rule.
3. The model asked long questions with several parts. The recorded people answered short, single ones. Both missed rules were asked about once, in such long questions.

Halden, Brookside Water and the second Larkspur run were not started.
