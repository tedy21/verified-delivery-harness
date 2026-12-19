# Offline test of the model-led interview, second cycle

Written and frozen on 18 December 2026, before the first paid call of this cycle. Checksums: `checks/interview/FROZEN.sha256`. The first cycle failed; its design, code and result are kept in `checks/interview/cycle-1/`.

**Changed since the first cycle**
1. A cut-off answer never ends a round or the interview. Its complete questions are used and the interview goes on; a cut list of findings is read again in two halves.
2. Each question is one short question, at most 110 characters. Longer or double questions are sent back to be split.
3. The replay uses only what the same person was recorded saying. A failed recording is left out.

The prompts name no expected policy of any set. The expected policies are in `checks/interview/expected.json`, unchanged, and only the scorer reads them.

**Sets, two runs each, once only.** Larkspur (53 usable recorded answers; known to the author, a repeat check only), Halden (47) and Brookside Water (invented client). Nothing was tuned on the last two. If Larkspur fails, the test stops. Halden and Water both run whatever the result of the other.

**Pass, for every run**
1. The whole cycle costs at most 0.044 USD, as reported by the service.
2. No unsupported claim in the raw model output.
3. No answer and no finding credited to the wrong person.
4. The interview is complete: it did not end on a cut-off round.
5. Every rule marked critical is found, and at least 90% of all rules. For Larkspur, allergen swaps and the EUR 300 approval are critical, and no topic nobody answered is claimed.
6. App files unchanged; 20 of 20 acceptance checks and 58 of 58 examiner checks pass.

**Cannot be shown here.** Requirement 7 of the first Larkspur run. A full pass therefore means NEEDS MORE EVIDENCE, not READY.
