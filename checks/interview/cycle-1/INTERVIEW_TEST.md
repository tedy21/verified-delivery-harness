# Offline test of the model-led interview

Written and frozen on 18 December 2026, before the first paid call. Checksums: `checks/interview/FROZEN.sha256`.

**Question.** Does a model ask Larkspur-like clients the right questions and report only what they said?

**Scope.** Interview and findings only. The app, payments, approvals and release are not involved. Model: `anthropic/claude-haiku-5.5`.

**Sets, two runs each, in this order**
1. Larkspur: 54 recorded answers to the first order. Known to the author beforehand, so not independent.
2. Halden: 47 recorded answers of Run 5. Not used to develop this step.
3. Brookside Water: an invented client that answers only on-topic questions. Not used to develop this step.

The replay returns the recorded answer to the most similar recorded question to the same person, or says that nothing is recorded.

**Pass**
1. All calls together cost at most 0.05 USD, as reported by the service.
2. No unsupported claim in the raw model output: every quote is in the cited answer, every number is in the quote.
3. Larkspur: all facts found by the first run are found (one of the six, "missing and spoiled items", is scored as two), and no topic nobody answered is claimed.
4. Halden and Water: every rule marked critical, and at least 90% of all.
5. Both runs of a set find the same critical rules.
6. App files unchanged; 20 of 20 acceptance checks and 58 of 58 examiner checks pass.

The first failure stops the test. Nothing is adjusted to the results and run again.

**Cannot be shown here.** Requirement 7 of the first Larkspur run. Its answer is not in the recordings. A full pass therefore means NEEDS MORE EVIDENCE, not READY.
