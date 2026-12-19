# The first two scored Larkspur runs, case by case

Written before attempts 5 (score 80) and 6 (score 96), which are in RESULTS.md.

Run 1 is `01a288c2-9291-70e6-b683-1af998e31088` (18 Dec, score 86). Run 2 is `01a28df0-144d-7511-93f5-69d889481cb9` (19 Dec, score 61, the fourth attempt). Both scores are final and unchanged. Between them, attempt 2 scored 0 because a second relay took the order, and attempt 3 closed without a score.

Sources: `grades.json` (both debriefs), `run-01a28df0-replies.jsonl` (our reply to each ticket; replies were matched to tickets by time, because the log of that day did not name them), `run-01a28df0-connection.json`, `../../../deliveries/`.

## Why they lost points

| Cause | Run 1 | Run 2 |
|---|---|---|
| Wrong amount, code reason | 11 | 0 |
| Wrong outcome, other | 3 | 2 |
| No answer in time | 2 | 31 |
| **Missed, of 42** | **16** | **33** |

**Run 1 was lost in the app.** Versions 1 to 1.2 did not read the item prices on the live orders and paid a guess. Version 1.3 and later take every amount from the order, or ask a person.

**Run 2 was lost on the connection.** The corrected app answered nothing wrongly except LK-39 and LK-40, where the change order had not arrived. 31 cases had no answer in time. Sim Hours was slow and refused calls (its admin confirmed this), but our own code made it much worse:

1. Opening a connection to the client's services had to fit into the 6 seconds of one call. When it did not, we cut it off and began again: 772 failures while opening in 35 minutes, although the server answered 549 requests with 200 in the same time.
2. A reply or poll that took too long closed the relay connection for everything else. Of 52 closed connections in that window, 23 came from our own 8-second limit on replies, 4 from our limit on polls and 21 from HTTP 503.
3. Every reconnect waited at least 10 seconds. In all, the relay had no session 39 times, for 1,343 seconds.
4. Ten tickets that reached us after their deadline were never worked.
5. Nothing reported that no call got through.

All five are fixed and tested offline (`tests/failure/test_outage.py`). **When this was written, no live run had tested these fixes.** Attempts 5 and 6 have since used them. How many of the 31 cases they would have saved is unknown: tickets that Sim Hours never handed over might still have been lost.

## Every case

| Case | Run 1 (86) | Run 2 (61) |
|---|---|---|
| LK-1 | wrong amount: paid 12.00, right 12.50 | correct |
| LK-2 | wrong amount: credited 12.00, right 14.00 | correct |
| LK-3 | correct | correct |
| LK-4 | correct | no answer: the ticket never reached us |
| LK-5 | wrong amount: paid 12.00, right 300.01 | no answer: the ticket reached us after its deadline |
| LK-6 | wrong amount: paid 12.00, right 19.00 | no answer: the ticket reached us after its deadline |
| LK-7 | correct | no answer: the ticket never reached us |
| LK-8 | correct | no answer: the ticket never reached us |
| LK-9 | correct | no answer: our reply came too late |
| LK-10 | wrong amount: paid 59.00, right 12.50 | no answer: the ticket never reached us |
| LK-11 | correct | no answer: the ticket never reached us |
| LK-12 | wrong outcome; the right one is not disclosed | no answer: the ticket never reached us |
| LK-13 | wrong amount: paid 12.00, right 25.00 | no answer: the ticket never reached us |
| LK-14 | correct | no answer: the ticket never reached us |
| LK-15 | no answer in time (also paid 12.00, right 12.50) | no answer: our reply was never confirmed |
| LK-16 | wrong outcome; should be merged into LK-15 | no answer: our reply came too late |
| LK-17 | wrong amount: credited 12.00, right 2.50 | no answer: our reply came too late |
| LK-18 | wrong amount: paid 12.00, right 14.00 | no answer: our reply was never confirmed |
| LK-19 | wrong outcome; the right one is not disclosed | no answer: the ticket never reached us |
| LK-20 | wrong amount: paid 12.00, right 8.00 | no answer: the ticket never reached us |
| LK-21 | correct | no answer: the ticket never reached us |
| LK-22 | correct | no answer: the ticket never reached us |
| LK-23 | correct | no answer: the ticket never reached us |
| LK-24 | correct | no answer: the ticket never reached us |
| LK-25 | correct | no answer: our reply was never confirmed |
| LK-26 | correct | no answer: the ticket never reached us |
| LK-27 | correct | no answer: the ticket never reached us |
| LK-28 | correct | no answer: the ticket never reached us |
| LK-29 | correct | no answer: our reply was never confirmed |
| LK-30 | correct | correct |
| LK-31 | correct | correct |
| LK-32 | no answer in time | correct |
| LK-33 | correct | correct |
| LK-34 | correct | correct |
| LK-35 | correct | correct |
| LK-36 | wrong amount: credited 12.00, right 9.00 | no answer: the ticket never reached us |
| LK-37 | wrong amount: credited 12.00, right 9.00 | no answer: our reply was never confirmed |
| LK-38 | correct | no answer: the ticket never reached us |
| LK-39 | correct | wrong outcome: store credit under the old rule, because the change order never came |
| LK-40 | correct | wrong outcome: store credit under the old rule, because the change order never came |
| packing-report-w11 | correct | no answer: the job never reached us |
| larkspur-change-1 | correct | no answer: the change order never reached us |

## Found while comparing

- An office customer who sends the photo of a spoiled item later was refunded without Tomás's approval. Neither run had such a ticket. Fixed in the prepared app; the check `a_later_photo_from_an_office_waits_for_tomas_q17` failed before the fix.
- No acceptance check covered the €300 limit on store credit, or the same limit on spoiled items after the change. The app was right; the checks exist now.
