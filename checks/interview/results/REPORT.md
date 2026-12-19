# Second cycle of the offline interview test, 18 December 2026: FAILED, stopped after the first run

Design: `docs/INTERVIEW_TEST.md`. Full record: `larkspur-1.json`. The model interview stays disabled.

| Call | Tokens in | Tokens out | Cost (USD) |
|---|---|---|---|
| Questions, round 1 | 3726 | 1447 | 0.0010961 |
| Questions, round 2 | 4957 | 1822 | 0.0014067 |
| Questions, round 3 | 6267 | 2248 | 0.0017507 |
| Questions, round 4 | 7675 | 424 | 0.0009795 |
| Findings (cut off, read again in halves) | 4335 | 4000 | 0.0024335 |
| Findings, first half | 2119 | 2316 | 0.0013699 |
| Findings, second half | 2506 | 2722 | 0.0016116 |
| Total | 31585 | 14979 | 0.0106480 |

| Requirement | Result |
|---|---|
| Allergen swaps, missing items, spoiled items, office approval | Found |
| EUR 300 approval limit | Missed: asked four times (q13, q26, q41, q45), never heard. The replay gave small talk or the refund rule |
| Cutoffs | Missed: the answer was given three times (q14, q25, q30) and left out of the findings |
| Merging duplicate tickets | Missed: never asked |

Unsupported claims: 0 of 7. Wrong attributions: 0. Incomplete rounds: 0 of 4.

The EUR 300 miss may be due to the replay: it picks the most similar recorded question, and that one had drawn small talk. The other two misses are the model's. The instruction to set aside answers that do not fit the question may have led it to drop the cutoffs.

Halden, Brookside Water and the second Larkspur run were not started, so there is no evidence from unseen cases.

Comparison without a model: the 19 prepared questions in `checks/larkspur/topics.json` heard 6 of the 7 on the same replay, including both the cutoffs and the EUR 300 limit. They missed merging. They were written with the recordings known, so this is not independent evidence either.
